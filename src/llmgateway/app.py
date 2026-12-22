"""FastAPI Data Plane, Control/Admin Plane, and Live Dashboard for llmGateWay."""

from __future__ import annotations

import asyncio
import hmac
import importlib
import inspect
import json
import math
import os
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from llmgateway.config import (
    GatewayConfig,
    GuardrailsConfig,
    ProviderConfig,
    VirtualKeyConfig,
)
from llmgateway.models import (
    CacheStatsSnapshot,
    CacheStatus,
    ChatCompletionChoice,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    CircuitState,
    GatewayCallMeta,
    GatewayOverviewSnapshot,
    ProviderStatusSnapshot,
    TenantUsageSnapshot,
    UsageInfo,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
DASHBOARD_HTML_PATH = STATIC_DIR / "dashboard.html"

_BEARER_SECRET_RE = re.compile(r"(?i)(bearer\s+)[^\s\"',;]+")
_SK_SECRET_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b")
_SSE_REPLAY_CHUNK_SIZE = 64


@dataclass(slots=True)
class GatewayRuntime:
    """Aggregated runtime dependencies for the llmGateWay FastAPI application."""

    config: GatewayConfig
    providers: dict[str, Any]
    breakers: Any
    limiter: Any
    router: Any
    cache: Any
    metrics: Any
    concurrency_sem: asyncio.Semaphore
    key_lookup: dict[str, VirtualKeyConfig]
    admin_secret: str | None = None
    guardrails_fn: Callable[[ChatCompletionRequest, GuardrailsConfig], Any] | None = None
    ledger: Any | None = None
    started_at: float = field(default_factory=time.monotonic)
    inflight_requests: int = 0


@dataclass(slots=True)
class _StreamAccumulator:
    """Incremental SSE parser capturing text, model, finish reason, and usage."""

    buf: str = ""
    text_parts: list[str] = field(default_factory=list)
    chunk_id: str | None = None
    created: int | None = None
    model: str | None = None
    finish_reason: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    saw_done: bool = False

    def feed(self, chunk_bytes: bytes) -> None:
        self.buf += chunk_bytes.decode("utf-8", errors="replace")
        if "\n" not in self.buf:
            return
        lines = self.buf.split("\n")
        self.buf = lines.pop()
        self._consume_lines(lines)

    def flush(self) -> None:
        if self.buf.strip():
            self._consume_lines([self.buf])
        self.buf = ""

    def _consume_lines(self, lines: list[str]) -> None:
        for raw_line in lines:
            line = raw_line.rstrip("\r").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload:
                continue
            if payload == "[DONE]":
                self.saw_done = True
                continue
            try:
                obj = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("id") and not self.chunk_id:
                self.chunk_id = str(obj["id"])
            if isinstance(obj.get("created"), int) and self.created is None:
                self.created = obj["created"]
            if obj.get("model"):
                self.model = str(obj["model"])
            choices = obj.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                choice0 = choices[0]
                delta = choice0.get("delta")
                if isinstance(delta, dict):
                    piece = delta.get("content")
                    if isinstance(piece, str):
                        self.text_parts.append(piece)
                fr = choice0.get("finish_reason")
                if isinstance(fr, str) and fr:
                    self.finish_reason = fr
            usage = obj.get("usage")
            if isinstance(usage, dict):
                pt = usage.get("prompt_tokens")
                ct = usage.get("completion_tokens")
                tt = usage.get("total_tokens")
                if isinstance(pt, int) and pt >= 0:
                    self.prompt_tokens = pt
                if isinstance(ct, int) and ct >= 0:
                    self.completion_tokens = ct
                if isinstance(tt, int) and tt >= 0:
                    self.total_tokens = tt


def build_key_lookup(config: GatewayConfig) -> dict[str, VirtualKeyConfig]:
    """Resolve configured virtual API keys into a secret -> key config mapping."""
    lookup: dict[str, VirtualKeyConfig] = {}
    for key_cfg in config.auth.keys:
        secret = key_cfg.resolve_secret()
        if secret:
            lookup[secret] = key_cfg
    return lookup


def resolve_admin_secret(config: GatewayConfig) -> str | None:
    """Resolve optional admin API key from config or environment."""
    if config.auth.admin_api_key and config.auth.admin_api_key.strip():
        return config.auth.admin_api_key.strip()
    if config.auth.admin_api_key_env:
        val = os.environ.get(config.auth.admin_api_key_env, "").strip()
        if val:
            return val
    return None


def _redact_secrets(text: str) -> str:
    """Strip bearer tokens and sk-* API keys from logs or upstream error messages."""
    redacted = _BEARER_SECRET_RE.sub(r"\1[REDACTED]", text)
    return _SK_SECRET_RE.sub("sk-[REDACTED]", redacted)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _call_with_accepted_kwargs(
    fn: Callable[..., Any],
    /,
    *pos_args: Any,
    **kwargs: Any,
) -> Any:
    """Call a function/constructor passing only keyword arguments its signature accepts."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*pos_args, **kwargs)
    params = sig.parameters
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if accepts_var_kw:
        return fn(*pos_args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(*pos_args, **filtered)


def _construct_from_candidates(
    module: Any,
    class_names: tuple[str, ...],
    candidate_kwargs: dict[str, Any],
    fallback_pos_args: tuple[Any, ...] = (),
) -> Any:
    """Instantiate the first matching class exported by a lazy-imported subsystem module."""
    for name in class_names:
        cls = getattr(module, name, None)
        if cls is None:
            continue
        try:
            return _call_with_accepted_kwargs(cls, **candidate_kwargs)
        except TypeError:
            if fallback_pos_args:
                return cls(*fallback_pos_args)
            raise
    raise ImportError(
        f"Module '{module.__name__}' does not export any of expected symbols: {class_names}"
    )


def build_production_runtime(config: GatewayConfig) -> GatewayRuntime:
    """Lazily import gateway subsystems and construct a full production GatewayRuntime."""
    providers_mod = importlib.import_module("llmgateway.providers")
    resilience_mod = importlib.import_module("llmgateway.resilience")
    routing_mod = importlib.import_module("llmgateway.routing")
    cache_mod = importlib.import_module("llmgateway.cache")
    guardrails_mod = importlib.import_module("llmgateway.guardrails")
    observability_mod = importlib.import_module("llmgateway.observability")

    # 1. Upstream providers
    providers: dict[str, Any] = {}
    batch_factory = getattr(providers_mod, "build_providers", None) or getattr(
        providers_mod, "create_providers", None
    )
    if callable(batch_factory):
        built = batch_factory(config.providers)
        if isinstance(built, dict):
            providers = built
        else:
            providers = {
                getattr(p, "name", cfg.name): p
                for cfg, p in zip(config.providers, built, strict=False)
            }
    else:
        single_factory = getattr(providers_mod, "build_provider", None) or getattr(
            providers_mod, "create_provider", None
        )
        for p_cfg in config.providers:
            if callable(single_factory):
                providers[p_cfg.name] = single_factory(p_cfg)
            elif p_cfg.kind == "mock_echo":
                providers[p_cfg.name] = providers_mod.MockEchoProvider(p_cfg)
            else:
                providers[p_cfg.name] = providers_mod.OpenAICompatibleProvider(p_cfg)

    # 2. Circuit breakers
    breakers_factory = getattr(resilience_mod, "build_circuit_breakers", None)
    if callable(breakers_factory):
        breakers: Any = _call_with_accepted_kwargs(
            breakers_factory,
            providers=config.providers,
            provider_configs=config.providers,
            config=config.circuit_breaker,
            gateway_config=config,
        )
    else:
        breaker_cls = resilience_mod.CircuitBreaker
        breakers = {}
        for p_cfg in config.providers:
            breakers[p_cfg.name] = _call_with_accepted_kwargs(
                breaker_cls,
                name=p_cfg.name,
                provider_name=p_cfg.name,
                config=config.circuit_breaker,
                enabled=config.circuit_breaker.enabled,
                failure_threshold=config.circuit_breaker.failure_threshold,
                recovery_timeout_seconds=config.circuit_breaker.recovery_timeout_seconds,
                half_open_max_calls=config.circuit_breaker.half_open_max_calls,
                slow_call_threshold_ms=config.circuit_breaker.slow_call_threshold_ms,
            )

    # 3. Dual RPM/TPM/budget rate limiter
    limiter = _construct_from_candidates(
        resilience_mod,
        (
            "RateLimiter",
            "DualRateLimiter",
            "TenantRateLimiter",
            "TokenBucketRateLimiter",
            "SlidingWindowRateLimiter",
        ),
        {
            "config": config.auth,
            "auth_config": config.auth,
            "gateway_config": config,
        },
    )

    # 4. Multi-provider router
    router = _construct_from_candidates(
        routing_mod,
        ("ProviderRouter", "GatewayRouter", "Router"),
        {
            "providers": config.providers,
            "provider_configs": config.providers,
            "routing_config": config.routing,
            "config": config.routing,
            "gateway_config": config,
            "breakers": breakers,
            "circuit_breakers": breakers,
        },
    )

    # 5. Two-tier exact + semantic cache
    cache = _construct_from_candidates(
        cache_mod,
        ("TwoTierCache", "GatewayCache", "ResponseCache", "SemanticCache"),
        {"config": config.cache, "cache_config": config.cache, "gateway_config": config},
        fallback_pos_args=(config.cache,),
    )

    # 6. Guardrails function
    guardrails_fn = getattr(guardrails_mod, "apply_guardrails", None)

    # 7. Observability & SQLite ledger
    ledger: Any | None = None
    if config.observability.sqlite_path:
        for ledger_cls_name in ("SQLiteLedger", "UsageLedger", "GatewayLedger", "TraceLedger"):
            ledger_cls = getattr(observability_mod, ledger_cls_name, None)
            if ledger_cls is not None:
                ledger = _call_with_accepted_kwargs(
                    ledger_cls,
                    db_path=config.observability.sqlite_path,
                    sqlite_path=config.observability.sqlite_path,
                    path=config.observability.sqlite_path,
                    config=config.observability,
                )
                break

    metrics = _construct_from_candidates(
        observability_mod,
        (
            "GatewayMetrics",
            "MetricsCollector",
            "ObservabilityService",
            "ObservabilityHub",
            "TelemetryCollector",
        ),
        {
            "config": config.observability,
            "observability_config": config.observability,
            "gateway_config": config,
            "ledger": ledger,
            "recent_traces_limit": config.observability.recent_traces_limit,
            "log_dir": config.observability.log_dir,
        },
    )

    return GatewayRuntime(
        config=config,
        providers=providers,
        breakers=breakers,
        limiter=limiter,
        router=router,
        cache=cache,
        metrics=metrics,
        concurrency_sem=asyncio.Semaphore(config.server.max_concurrent_requests),
        key_lookup=build_key_lookup(config),
        admin_secret=resolve_admin_secret(config),
        guardrails_fn=guardrails_fn,
        ledger=ledger,
    )


def _extract_bearer_token(request: Request) -> str | None:
    auth = request.headers.get("authorization")
    if not auth:
        return None
    parts = auth.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        token = parts[1].strip()
        return token or None
    return None


def _lookup_virtual_key(
    token: str | None,
    key_lookup: dict[str, VirtualKeyConfig],
) -> VirtualKeyConfig | None:
    if not token or not key_lookup:
        return None
    matched: VirtualKeyConfig | None = None
    for secret, cfg in key_lookup.items():
        if hmac.compare_digest(token, secret):
            matched = cfg
    return matched


def _openai_error_response(
    status_code: int,
    message: str,
    *,
    error_type: str = "gateway_error",
    code: str = "gateway_error",
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "message": _redact_secrets(message),
                "type": error_type,
                "code": code,
            }
        },
        headers=headers,
    )


def _authorize_admin(request: Request, runtime: GatewayRuntime) -> JSONResponse | None:
    """Validate optional admin credentials; open on local dev when admin_secret is unset."""
    secret = runtime.admin_secret
    if not secret:
        return None
    candidate = (request.headers.get("x-admin-key") or "").strip() or _extract_bearer_token(request)
    if not candidate:
        return _openai_error_response(
            401,
            "Admin credentials required.",
            error_type="authentication_error",
            code="admin_auth_required",
        )
    if hmac.compare_digest(candidate, secret):
        return None
    vk = _lookup_virtual_key(candidate, runtime.key_lookup)
    if vk is not None:
        if vk.is_admin:
            return None
        return _openai_error_response(
            403,
            "API key does not have admin privileges.",
            error_type="permission_error",
            code="admin_forbidden",
        )
    return _openai_error_response(
        401,
        "Invalid admin credentials.",
        error_type="authentication_error",
        code="invalid_admin_key",
    )


def _estimate_prompt_tokens(req: ChatCompletionRequest) -> int:
    total_chars = 0
    for msg in req.messages:
        content = msg.content
        if isinstance(content, str):
            total_chars += len(content)
        elif content is not None:
            total_chars += len(json.dumps(content, ensure_ascii=False, default=str))
        if msg.tool_calls:
            total_chars += len(json.dumps(msg.tool_calls, ensure_ascii=False, default=str))
    return max(1, (total_chars + 3) // 4 + len(req.messages) * 3)


def _estimate_cost_usd(
    provider: Any,
    provider_cfg: ProviderConfig | None,
    prompt_tokens: int,
    completion_tokens: int,
) -> float:
    estimate_fn = getattr(provider, "estimate_cost", None)
    if callable(estimate_fn):
        try:
            return float(estimate_fn(prompt_tokens, completion_tokens))
        except TypeError:
            pass
    if provider_cfg is None:
        return 0.0
    input_cost = (max(0, prompt_tokens) / 1_000_000.0) * provider_cfg.input_cost_per_1m_usd
    output_cost = (max(0, completion_tokens) / 1_000_000.0) * provider_cfg.output_cost_per_1m_usd
    return round(input_cost + output_cost, 10)


def _format_cost_header(cost_usd: float) -> str:
    if cost_usd <= 0.0:
        return "0"
    formatted = f"{cost_usd:.8f}".rstrip("0").rstrip(".")
    return formatted or "0"


def _get_provider_config(
    runtime: GatewayRuntime,
    name: str,
    provider: Any | None = None,
) -> ProviderConfig | None:
    if provider is not None:
        cfg = getattr(provider, "config", None)
        if isinstance(cfg, ProviderConfig):
            return cfg
    for p_cfg in runtime.config.providers:
        if p_cfg.name == name:
            return p_cfg
    return None


def _get_breaker(breakers: Any, provider_name: str) -> Any | None:
    if breakers is None:
        return None
    if isinstance(breakers, dict):
        return breakers.get(provider_name)
    getter = getattr(breakers, "get", None)
    if callable(getter):
        return getter(provider_name)
    return None


def _breaker_state(breaker: Any) -> CircuitState:
    if breaker is None:
        return "closed"
    raw = getattr(breaker, "state", "closed")
    if callable(raw):
        raw = raw()
    state_str = str(raw).lower()
    if state_str in ("closed", "open", "half_open"):
        return state_str  # type: ignore[return-value]
    return "closed"


def _breaker_record_success(breaker: Any, latency_ms: float) -> None:
    if breaker is None:
        return
    fn = getattr(breaker, "record_success", None)
    if callable(fn):
        _call_with_accepted_kwargs(fn, latency_ms=latency_ms)


def _breaker_record_failure(breaker: Any, error_msg: str) -> None:
    if breaker is None:
        return
    fn = getattr(breaker, "record_failure", None)
    if not callable(fn):
        return
    safe_msg = _redact_secrets(error_msg)
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        fn(safe_msg)
        return
    params = list(sig.parameters.values())
    if not params:
        fn()
        return
    kw_names = {p.name for p in params}
    for key in ("error", "reason", "message"):
        if key in kw_names:
            fn(**{key: safe_msg})
            return
    fn(safe_msg)


def _breaker_reset(breaker: Any) -> None:
    if breaker is None:
        return
    fn = getattr(breaker, "reset", None)
    if callable(fn):
        fn()


def _breaker_trip(breaker: Any, reason: str = "manual_admin_trip") -> None:
    if breaker is None:
        return
    for method_name in ("trip", "force_open", "open"):
        fn = getattr(breaker, method_name, None)
        if callable(fn):
            _call_with_accepted_kwargs(fn, reason=reason, error=reason)
            return


def _router_select_candidates(router: Any, model: str) -> list[str]:
    if router is None:
        return []
    raw = router.select_candidates(model)
    result: list[str] = []
    for item in raw:
        if isinstance(item, str):
            result.append(item)
        else:
            name = getattr(item, "name", getattr(item, "provider_name", None))
            if isinstance(name, str) and name:
                result.append(name)
    return result


def _router_record_latency(router: Any, provider_name: str, latency_ms: float) -> None:
    if router is None:
        return
    for method_name in ("record_latency", "observe_latency", "update_latency"):
        fn = getattr(router, method_name, None)
        if callable(fn):
            fn(provider_name, latency_ms)
            return


def _router_ewma_latency(router: Any, provider_name: str) -> float:
    if router is None:
        return 0.0
    for method_name in ("get_ewma_latency", "ewma_latency"):
        fn = getattr(router, method_name, None)
        if callable(fn):
            val = fn(provider_name)
            return float(val) if val is not None else 0.0
    ewma_map = getattr(router, "ewma_latencies", None) or getattr(router, "_ewma", None)
    if isinstance(ewma_map, dict):
        val = ewma_map.get(provider_name)
        return float(val) if val is not None else 0.0
    return 0.0


async def _limiter_check(
    limiter: Any,
    *,
    key_id: str,
    tenant: str,
    estimated_tokens: int,
    rpm_limit: int,
    tpm_limit: int,
    daily_budget_usd: float,
) -> tuple[bool, str | None, float, int, int]:
    if limiter is None:
        return True, None, 0.0, rpm_limit, tpm_limit
    fn = getattr(limiter, "check_and_consume", None)
    if not callable(fn):
        return True, None, 0.0, rpm_limit, tpm_limit
    decision = await _maybe_await(
        _call_with_accepted_kwargs(
            fn,
            key_id=key_id,
            tenant=tenant,
            estimated_tokens=estimated_tokens,
            tokens=estimated_tokens,
            rpm_limit=rpm_limit,
            tpm_limit=tpm_limit,
            daily_budget_usd=daily_budget_usd,
            budget_usd=daily_budget_usd,
        )
    )
    allowed = bool(getattr(decision, "allowed", True))
    reason = getattr(decision, "reason", None)
    retry_after = float(
        getattr(decision, "retry_after_seconds", getattr(decision, "retry_after", 1.0)) or 0.0
    )
    remaining_rpm = max(0, int(getattr(decision, "remaining_rpm", rpm_limit)))
    remaining_tpm = max(0, int(getattr(decision, "remaining_tpm", tpm_limit)))
    return allowed, reason, retry_after, remaining_rpm, remaining_tpm


async def _limiter_reconcile(
    limiter: Any,
    *,
    key_id: str,
    tenant: str,
    estimated_tokens: int,
    actual_tokens: int,
    cost_usd: float,
) -> None:
    if limiter is None:
        return
    for method_name in ("reconcile_usage", "record_usage", "reconcile", "consume_actual"):
        fn = getattr(limiter, method_name, None)
        if callable(fn):
            await _maybe_await(
                _call_with_accepted_kwargs(
                    fn,
                    key_id=key_id,
                    tenant=tenant,
                    estimated_tokens=estimated_tokens,
                    actual_tokens=actual_tokens,
                    total_tokens=actual_tokens,
                    tokens=actual_tokens,
                    cost_usd=cost_usd,
                    estimated_cost_usd=cost_usd,
                )
            )
            return


def _run_guardrails(
    runtime: GatewayRuntime,
    body: ChatCompletionRequest,
) -> tuple[bool, ChatCompletionRequest, str | None, str | None, int, bool]:
    fn = runtime.guardrails_fn
    if fn is None:
        try:
            guardrails_mod = importlib.import_module("llmgateway.guardrails")
            fn = getattr(guardrails_mod, "apply_guardrails", None)
        except ImportError:
            fn = None
    if fn is None:
        return True, body, None, None, 0, False

    res = fn(body, runtime.config.guardrails)
    allowed = bool(getattr(res, "allowed", True))
    sanitized = getattr(res, "sanitized_request", getattr(res, "request", body))
    if not isinstance(sanitized, ChatCompletionRequest):
        sanitized = body
    block_reason = getattr(res, "block_reason", None)
    block_message = getattr(res, "block_message", None)
    pii_redacted_count = int(getattr(res, "pii_redacted_count", 0) or 0)
    injection_flagged = bool(getattr(res, "injection_flagged", False))
    return allowed, sanitized, block_reason, block_message, pii_redacted_count, injection_flagged


def _coerce_completion_response(
    raw: Any,
    fallback_model: str,
) -> ChatCompletionResponse:
    if isinstance(raw, ChatCompletionResponse):
        return raw
    if isinstance(raw, dict):
        return ChatCompletionResponse.model_validate(raw)
    nested = getattr(raw, "response", None)
    if isinstance(nested, ChatCompletionResponse):
        return nested
    if isinstance(nested, dict):
        return ChatCompletionResponse.model_validate(nested)
    return ChatCompletionResponse(
        id=f"chatcmpl-{uuid4().hex[:12]}",
        created=int(time.time()),
        model=fallback_model,
        choices=[ChatCompletionChoice(index=0, message=ChatMessage(role="assistant", content=""))],
    )


async def _cache_lookup(
    cache: Any,
    req: ChatCompletionRequest,
    *,
    bypass: bool,
    enabled: bool,
) -> tuple[CacheStatus, ChatCompletionResponse | None, float | None]:
    if not enabled or cache is None:
        return ("bypass" if bypass else "miss"), None, None
    lookup_fn = getattr(cache, "lookup", None) or getattr(cache, "get", None)
    if not callable(lookup_fn):
        return ("bypass" if bypass else "miss"), None, None

    if bypass:
        # Let cache record bypass telemetry if its lookup accepts `bypass` or `record_bypass`.
        try:
            sig = inspect.signature(lookup_fn)
            if "bypass" in sig.parameters:
                await _maybe_await(lookup_fn(req, bypass=True))
                return "bypass", None, None
        except (TypeError, ValueError):
            pass
        rec_bypass = getattr(cache, "record_bypass", None)
        if callable(rec_bypass):
            rec_bypass()
        return "bypass", None, None

    res = await _maybe_await(_call_with_accepted_kwargs(lookup_fn, req, bypass=False))
    if res is None:
        return "miss", None, None
    raw_status = str(getattr(res, "status", "miss"))
    status: CacheStatus = (
        raw_status
        if raw_status in ("miss", "exact_hit", "semantic_hit", "bypass")
        else "miss"
    )  # type: ignore[assignment]
    similarity_raw = getattr(res, "similarity", None)
    similarity = float(similarity_raw) if similarity_raw is not None else None
    payload = getattr(res, "response", getattr(res, "payload", getattr(res, "value", None)))
    if status in ("exact_hit", "semantic_hit") and payload is not None:
        return status, _coerce_completion_response(payload, req.model), similarity
    return status, None, similarity


async def _cache_store(
    cache: Any,
    req: ChatCompletionRequest,
    response: ChatCompletionResponse,
    *,
    enabled: bool,
) -> None:
    if not enabled or cache is None:
        return
    for method_name in ("store", "put", "set"):
        fn = getattr(cache, method_name, None)
        if callable(fn):
            await _maybe_await(fn(req, response))
            return


def _cache_stats(cache: Any, *, enabled: bool) -> CacheStatsSnapshot:
    if cache is None:
        return CacheStatsSnapshot(enabled=enabled)
    for method_name in ("stats", "snapshot", "get_stats"):
        fn = getattr(cache, method_name, None)
        if callable(fn):
            res = fn()
            if isinstance(res, CacheStatsSnapshot):
                return res
            if isinstance(res, dict):
                return CacheStatsSnapshot.model_validate(res)
    return CacheStatsSnapshot(enabled=enabled)


async def _cache_clear(cache: Any) -> int:
    if cache is None:
        return 0
    fn = getattr(cache, "clear", None)
    if callable(fn):
        res = await _maybe_await(fn())
        return int(res) if isinstance(res, int) else 0
    return 0


def _inc_inflight(runtime: GatewayRuntime) -> None:
    runtime.inflight_requests += 1
    fn = getattr(runtime.metrics, "inc_inflight", None)
    if callable(fn):
        fn()


def _dec_inflight(runtime: GatewayRuntime) -> None:
    runtime.inflight_requests = max(0, runtime.inflight_requests - 1)
    fn = getattr(runtime.metrics, "dec_inflight", None)
    if callable(fn):
        fn()


async def _record_call_meta(runtime: GatewayRuntime, meta: GatewayCallMeta) -> None:
    metrics = runtime.metrics
    metrics_owns_ledger = False
    if metrics is not None:
        metrics_owns_ledger = getattr(metrics, "ledger", None) is runtime.ledger and (
            runtime.ledger is not None
        )
        for method_name in ("record", "record_call", "record_request"):
            fn = getattr(metrics, method_name, None)
            if callable(fn):
                await _maybe_await(fn(meta))
                break
    if runtime.ledger is not None and not metrics_owns_ledger:
        for method_name in ("record", "write", "insert", "record_call"):
            fn = getattr(runtime.ledger, method_name, None)
            if callable(fn):
                await _maybe_await(fn(meta))
                break


def _build_provider_snapshot(
    runtime: GatewayRuntime,
    cfg: ProviderConfig,
) -> ProviderStatusSnapshot:
    breaker = _get_breaker(runtime.breakers, cfg.name)
    ewma_ms = round(_router_ewma_latency(runtime.router, cfg.name), 2)
    if breaker is not None:
        snap_fn = getattr(breaker, "snapshot", None)
        if callable(snap_fn):
            snap = _call_with_accepted_kwargs(
                snap_fn,
                provider_config=cfg,
                config=cfg,
                ewma_latency_ms=ewma_ms,
            )
            if isinstance(snap, ProviderStatusSnapshot):
                last_err = _redact_secrets(snap.last_error) if snap.last_error else None
                return snap.model_copy(
                    update={
                        "kind": cfg.kind,
                        "enabled": cfg.enabled,
                        "priority": cfg.priority,
                        "weight": cfg.weight,
                        "ewma_latency_ms": ewma_ms,
                        "last_error": last_err,
                    }
                )

    state: CircuitState = (
        _breaker_state(breaker) if runtime.config.circuit_breaker.enabled else "closed"
    )
    consecutive_failures = int(getattr(breaker, "consecutive_failures", 0) or 0)
    total_requests = int(getattr(breaker, "total_requests", 0) or 0)
    total_failures = int(getattr(breaker, "total_failures", 0) or 0)
    last_error_raw = getattr(breaker, "last_error", None)
    last_error = _redact_secrets(str(last_error_raw)) if last_error_raw else None
    cooldown_attr = getattr(breaker, "cooldown_remaining_seconds", 0.0)
    if callable(cooldown_attr):
        cooldown_val = float(cooldown_attr() or 0.0)
    else:
        cooldown_fn = getattr(breaker, "cooldown_remaining", None)
        cooldown_val = (
            float(cooldown_fn() or 0.0)
            if callable(cooldown_fn)
            else float(cooldown_attr or 0.0)
        )

    return ProviderStatusSnapshot(
        name=cfg.name,
        kind=cfg.kind,
        enabled=cfg.enabled,
        priority=cfg.priority,
        weight=cfg.weight,
        circuit_state=state,
        consecutive_failures=consecutive_failures,
        total_requests=total_requests,
        total_failures=total_failures,
        ewma_latency_ms=ewma_ms,
        last_error=last_error,
        cooldown_remaining_seconds=round(max(0.0, cooldown_val), 2),
    )


def _build_all_provider_snapshots(runtime: GatewayRuntime) -> list[ProviderStatusSnapshot]:
    return [_build_provider_snapshot(runtime, cfg) for cfg in runtime.config.providers]


def _compute_health_summary(runtime: GatewayRuntime) -> tuple[int, dict[str, Any]]:
    snapshots = _build_all_provider_snapshots(runtime)
    providers_total = len(snapshots)
    providers_healthy = sum(
        1 for p in snapshots if p.enabled and p.circuit_state != "open"
    )
    storage_status = "ok"
    if runtime.ledger is not None:
        ping_fn = getattr(runtime.ledger, "ping", None) or getattr(
            runtime.ledger, "is_healthy", None
        )
        if callable(ping_fn):
            try:
                if not ping_fn():
                    storage_status = "degraded"
            except Exception:
                storage_status = "degraded"
    healthy = providers_healthy >= 1 and storage_status == "ok"
    payload = {
        "status": "ok" if healthy else "degraded",
        "storage": storage_status,
        "providers_total": providers_total,
        "providers_healthy": providers_healthy,
        "routing_strategy": runtime.config.routing.strategy,
        "cache_enabled": runtime.config.cache.enabled,
    }
    return (200 if healthy else 503), payload


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    idx = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(sorted_vals[lo], 2)
    frac = idx - lo
    return round(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac, 2)


def _build_overview_snapshot(runtime: GatewayRuntime) -> GatewayOverviewSnapshot:
    providers = _build_all_provider_snapshots(runtime)
    cache_stats = _cache_stats(runtime.cache, enabled=runtime.config.cache.enabled)
    providers_healthy = sum(1 for p in providers if p.enabled and p.circuit_state != "open")
    status: Literal["ok", "degraded"] = "ok" if providers_healthy >= 1 else "degraded"
    uptime_seconds = round(max(0.0, time.monotonic() - runtime.started_at), 2)

    metrics = runtime.metrics
    if metrics is not None:
        for method_name in ("build_overview", "overview", "snapshot"):
            fn = getattr(metrics, method_name, None)
            if callable(fn):
                raw = _call_with_accepted_kwargs(
                    fn,
                    providers=providers,
                    cache=cache_stats,
                    routing_strategy=runtime.config.routing.strategy,
                    status=status,
                    inflight_requests=runtime.inflight_requests,
                    uptime_seconds=uptime_seconds,
                )
                if isinstance(raw, GatewayOverviewSnapshot):
                    return raw.model_copy(
                        update={
                            "status": status,
                            "uptime_seconds": raw.uptime_seconds or uptime_seconds,
                            "inflight_requests": runtime.inflight_requests,
                            "routing_strategy": runtime.config.routing.strategy,
                            "providers": providers,
                            "cache": cache_stats,
                        }
                    )
                if isinstance(raw, dict):
                    merged = {
                        **raw,
                        "status": status,
                        "inflight_requests": runtime.inflight_requests,
                        "routing_strategy": runtime.config.routing.strategy,
                        "providers": providers,
                        "cache": cache_stats,
                    }
                    merged.setdefault("uptime_seconds", uptime_seconds)
                    return GatewayOverviewSnapshot.model_validate(merged)

    # Generic fallback when a lightweight stub metrics collector stores records directly.
    records: list[GatewayCallMeta] = list(getattr(metrics, "records", []) or [])
    total_requests = len(records)
    total_errors = sum(1 for r in records if r.status_code >= 400)
    error_rate = round(total_errors / total_requests, 4) if total_requests else 0.0
    latencies = sorted(r.latency_ms for r in records)
    ttfts = [r.ttft_ms for r in records if r.ttft_ms is not None]
    avg_ttft = round(sum(ttfts) / len(ttfts), 2) if ttfts else None
    total_tokens = sum(r.total_tokens for r in records)
    total_cost = round(sum(r.estimated_cost_usd for r in records), 8)

    tenant_map: dict[str, TenantUsageSnapshot] = {}
    for rec in records:
        entry = tenant_map.get(rec.tenant)
        if entry is None:
            entry = TenantUsageSnapshot(tenant=rec.tenant)
            tenant_map[rec.tenant] = entry
        entry.requests += 1
        if rec.status_code >= 400:
            entry.errors += 1
        if rec.cache_status in ("exact_hit", "semantic_hit"):
            entry.cache_hits += 1
        entry.prompt_tokens += rec.prompt_tokens
        entry.completion_tokens += rec.completion_tokens
        entry.estimated_cost_usd = round(entry.estimated_cost_usd + rec.estimated_cost_usd, 8)

    recent_limit = runtime.config.observability.recent_traces_limit
    recent = list(reversed(records[-recent_limit:]))

    return GatewayOverviewSnapshot(
        status=status,
        uptime_seconds=uptime_seconds,
        inflight_requests=runtime.inflight_requests,
        total_requests=total_requests,
        total_errors=total_errors,
        error_rate=error_rate,
        p50_ms=_percentile(latencies, 50.0),
        p95_ms=_percentile(latencies, 95.0),
        p99_ms=_percentile(latencies, 99.0),
        avg_ttft_ms=avg_ttft,
        total_tokens=total_tokens,
        total_cost_usd=total_cost,
        routing_strategy=runtime.config.routing.strategy,
        providers=providers,
        cache=cache_stats,
        tenants=sorted(tenant_map.values(), key=lambda t: t.tenant),
        recent_requests=recent,
    )


def _render_prometheus_metrics(runtime: GatewayRuntime) -> str:
    providers = _build_all_provider_snapshots(runtime)
    cache_stats = _cache_stats(runtime.cache, enabled=runtime.config.cache.enabled)
    metrics = runtime.metrics
    if metrics is not None:
        for method_name in ("render_prometheus", "export_prometheus", "prometheus_text"):
            fn = getattr(metrics, method_name, None)
            if callable(fn):
                return str(
                    _call_with_accepted_kwargs(
                        fn,
                        providers=providers,
                        cache=cache_stats,
                        inflight_requests=runtime.inflight_requests,
                    )
                )

    overview = _build_overview_snapshot(runtime)
    state_code = {"closed": 0, "half_open": 1, "open": 2}
    lines = [
        "# HELP llmgateway_requests_total Total gateway requests processed.",
        "# TYPE llmgateway_requests_total counter",
        f"llmgateway_requests_total {overview.total_requests}",
        "# HELP llmgateway_errors_total Total gateway error responses.",
        "# TYPE llmgateway_errors_total counter",
        f"llmgateway_errors_total {overview.total_errors}",
        "# HELP llmgateway_inflight_requests Current active in-flight requests.",
        "# TYPE llmgateway_inflight_requests gauge",
        f"llmgateway_inflight_requests {overview.inflight_requests}",
        "# HELP llmgateway_tokens_total Total tokens processed across tenants.",
        "# TYPE llmgateway_tokens_total counter",
        f"llmgateway_tokens_total {overview.total_tokens}",
        "# HELP llmgateway_cost_usd_total Estimated cumulative USD cost.",
        "# TYPE llmgateway_cost_usd_total counter",
        f"llmgateway_cost_usd_total {overview.total_cost_usd:.8f}",
        "# HELP llmgateway_cache_hit_rate Cache hit ratio.",
        "# TYPE llmgateway_cache_hit_rate gauge",
        f"llmgateway_cache_hit_rate {overview.cache.hit_rate:.6f}",
        "# HELP llmgateway_circuit_breaker_state Provider breaker state (0=closed,1=half,2=open).",
        "# TYPE llmgateway_circuit_breaker_state gauge",
    ]
    for p in overview.providers:
        safe_name = p.name.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(
            f'llmgateway_circuit_breaker_state{{provider="{safe_name}"}} '
            f"{state_code.get(p.circuit_state, 0)}"
        )
    lines.append("")
    return "\n".join(lines)


def _default_error_code(status_code: int) -> str:
    return {
        400: "upstream_bad_request",
        429: "upstream_rate_limited",
        502: "upstream_bad_gateway",
        503: "upstream_unavailable",
        504: "upstream_timeout",
    }.get(status_code, "upstream_error")


def _classify_upstream_error(
    exc: Exception,
    retry_on_statuses: list[int],
) -> tuple[int, str, str, bool, float | None]:
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)):
        return (
            504,
            "upstream_timeout",
            "Upstream provider timed out.",
            504 in retry_on_statuses,
            None,
        )
    if isinstance(exc, (httpx.ConnectError, httpx.NetworkError, ConnectionError)):
        return (
            502,
            "upstream_connection_error",
            _redact_secrets(f"Upstream connection error: {exc}"),
            502 in retry_on_statuses,
            None,
        )

    raw_status_attr = getattr(exc, "status_code", None)
    if isinstance(raw_status_attr, int):
        raw_status = raw_status_attr
        explicit_retryable = getattr(exc, "retryable", None)
        retryable = (
            bool(explicit_retryable)
            if explicit_retryable is not None
            else (raw_status in retry_on_statuses)
        )
        if raw_status in (400, 404, 422, 429, 502, 503, 504):
            mapped_status = raw_status
        elif raw_status >= 500 or raw_status in (401, 403):
            mapped_status = 502
        else:
            mapped_status = 502
        err_code = str(
            getattr(exc, "error_code", None)
            or getattr(exc, "code", None)
            or _default_error_code(mapped_status)
        )
        msg_raw = getattr(exc, "message", None) or str(exc) or "Upstream provider failed."
        retry_after_raw = getattr(exc, "retry_after", getattr(exc, "retry_after_seconds", None))
        retry_after = float(retry_after_raw) if retry_after_raw is not None else None
        return mapped_status, err_code, _redact_secrets(str(msg_raw)), retryable, retry_after

    return (
        502,
        "upstream_error",
        _redact_secrets(f"Upstream provider error: {exc}"),
        502 in retry_on_statuses,
        None,
    )


def _normalize_sse_bytes(chunk: Any) -> bytes:
    if isinstance(chunk, bytes):
        return chunk
    if isinstance(chunk, bytearray):
        return bytes(chunk)
    if isinstance(chunk, str):
        stripped = chunk.lstrip()
        if stripped.startswith(("data:", ":", "event:", "id:", "retry:")):
            return chunk.encode("utf-8")
        return f"data: {chunk}\n\n".encode()
    if isinstance(chunk, dict):
        return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
    raw = getattr(chunk, "raw", getattr(chunk, "data", None))
    if raw is not None:
        return _normalize_sse_bytes(raw)
    return f"data: {chunk}\n\n".encode()


async def _build_cached_sse_replay(
    cached: ChatCompletionResponse,
    *,
    include_usage: bool = False,
) -> AsyncIterator[bytes]:
    choice = cached.choices[0] if cached.choices else None
    msg = choice.message if choice else ChatMessage(role="assistant", content="")
    finish_reason = (choice.finish_reason if choice else None) or "stop"
    chunk_id = cached.id or f"chatcmpl-{uuid4().hex[:12]}"
    created = cached.created or int(time.time())
    model = cached.model

    def _frame(
        delta: dict[str, Any],
        fr: str | None = None,
        usage: dict[str, Any] | None = None,
    ) -> bytes:
        payload: dict[str, Any] = {
            "id": chunk_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": fr}],
        }
        if usage is not None:
            payload["usage"] = usage
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()

    content = msg.content
    if isinstance(content, str) and content:
        slices = [
            content[i : i + _SSE_REPLAY_CHUNK_SIZE]
            for i in range(0, len(content), _SSE_REPLAY_CHUNK_SIZE)
        ]
        yield _frame({"role": "assistant", "content": slices[0]})
        for part in slices[1:]:
            yield _frame({"content": part})
    elif msg.tool_calls:
        yield _frame(
            {
                "role": "assistant",
                "content": content,
                "tool_calls": msg.tool_calls,
            }
        )
    else:
        yield _frame({"role": "assistant", "content": "" if content is None else content})

    usage_dict = cached.usage.model_dump(mode="json") if include_usage else None
    yield _frame({}, fr=finish_reason, usage=usage_dict)
    yield b"data: [DONE]\n\n"


async def _close_async_iter(gen: Any) -> None:
    aclose = getattr(gen, "aclose", None)
    if callable(aclose):
        try:
            await aclose()
        except Exception:
            pass


async def _close_runtime(runtime: GatewayRuntime) -> None:
    for provider in runtime.providers.values():
        for method_name in ("aclose", "close"):
            fn = getattr(provider, method_name, None)
            if callable(fn):
                try:
                    await _maybe_await(fn())
                except Exception:
                    pass
                break

    closed_ids: set[int] = set()
    for resource in (runtime.ledger, runtime.metrics):
        if resource is None or id(resource) in closed_ids:
            continue
        closed_ids.add(id(resource))
        for method_name in ("aclose", "close"):
            fn = getattr(resource, method_name, None)
            if callable(fn):
                try:
                    await _maybe_await(fn())
                except Exception:
                    pass
                break


def create_gateway_app(
    config: GatewayConfig | None = None,
    *,
    runtime: Any | None = None,
) -> FastAPI:
    """Create the llmGateWay FastAPI application with data plane, admin plane, and dashboard."""
    if runtime is None:
        resolved_config = config or GatewayConfig()
        rt = build_production_runtime(resolved_config)
    else:
        rt = runtime
        if config is not None and getattr(rt, "config", None) is None:
            rt.config = config
        if not hasattr(rt, "started_at"):
            rt.started_at = time.monotonic()
        if not hasattr(rt, "inflight_requests"):
            rt.inflight_requests = 0

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await _close_runtime(rt)

    app = FastAPI(
        title="llmGateWay",
        version="0.1.0",
        description="Enterprise OpenAI/DeepSeek-compatible AI Gateway.",
        lifespan=lifespan,
    )
    app.state.runtime = rt

    async def chat_completions(body: ChatCompletionRequest, request: Request) -> Response:
        start_ts = time.perf_counter()
        raw_req_id = (request.headers.get("x-request-id") or "").strip()
        req_id = raw_req_id or f"gw-{uuid4().hex[:16]}"
        cfg = rt.config

        # 1 & 2. Virtual API key authentication & model allowlist
        token = _extract_bearer_token(request)
        vk = _lookup_virtual_key(token, rt.key_lookup)
        if cfg.auth.require_api_key and vk is None:
            latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
            await _record_call_meta(
                rt,
                GatewayCallMeta(
                    request_id=req_id,
                    tenant="anonymous",
                    key_id="anonymous",
                    requested_model=body.model,
                    stream=body.stream,
                    status_code=401,
                    latency_ms=latency_ms,
                    error_code="invalid_api_key",
                ),
            )
            return _openai_error_response(
                401,
                "Invalid or missing API key.",
                error_type="authentication_error",
                code="invalid_api_key",
                headers={"X-Request-ID": req_id},
            )

        if vk is not None:
            tenant = vk.tenant
            key_id = vk.key_id
            rpm_limit = vk.rpm_limit
            tpm_limit = vk.tpm_limit
            daily_budget_usd = vk.daily_budget_usd
            if vk.allowed_models and body.model not in vk.allowed_models:
                latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
                await _record_call_meta(
                    rt,
                    GatewayCallMeta(
                        request_id=req_id,
                        tenant=tenant,
                        key_id=key_id,
                        requested_model=body.model,
                        stream=body.stream,
                        status_code=403,
                        latency_ms=latency_ms,
                        error_code="model_not_allowed",
                    ),
                )
                return _openai_error_response(
                    403,
                    f"Model '{body.model}' is not permitted for key '{vk.key_id}'.",
                    error_type="permission_error",
                    code="model_not_allowed",
                    headers={"X-Request-ID": req_id},
                )
        else:
            tenant = "default"
            key_id = "anonymous"
            rpm_limit = cfg.auth.default_rpm_limit
            tpm_limit = cfg.auth.default_tpm_limit
            daily_budget_usd = cfg.auth.default_daily_budget_usd

        # 3. Global concurrency protection (non-blocking acquire)
        if rt.concurrency_sem.locked():
            latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
            await _record_call_meta(
                rt,
                GatewayCallMeta(
                    request_id=req_id,
                    tenant=tenant,
                    key_id=key_id,
                    requested_model=body.model,
                    stream=body.stream,
                    status_code=503,
                    latency_ms=latency_ms,
                    error_code="gateway_overloaded",
                ),
            )
            return _openai_error_response(
                503,
                "Gateway concurrency limit exceeded. Please retry shortly.",
                error_type="gateway_error",
                code="gateway_overloaded",
                headers={"X-Request-ID": req_id, "Retry-After": "1"},
            )

        await rt.concurrency_sem.acquire()
        _inc_inflight(rt)
        released = False
        ownership_transferred = False

        def _release_slot() -> None:
            nonlocal released
            if not released:
                released = True
                _dec_inflight(rt)
                rt.concurrency_sem.release()

        try:
            # 4. Dual RPM/TPM/budget rate limit
            est_tokens = _estimate_prompt_tokens(body)
            rl_allowed, rl_reason, retry_after, rem_rpm, rem_tpm = await _limiter_check(
                rt.limiter,
                key_id=key_id,
                tenant=tenant,
                estimated_tokens=est_tokens,
                rpm_limit=rpm_limit,
                tpm_limit=tpm_limit,
                daily_budget_usd=daily_budget_usd,
            )
            rl_headers = {
                "X-Request-ID": req_id,
                "X-RateLimit-Remaining-RPM": str(rem_rpm),
                "X-RateLimit-Remaining-TPM": str(rem_tpm),
            }
            if not rl_allowed:
                code = rl_reason or "rate_limit_exceeded"
                latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
                await _record_call_meta(
                    rt,
                    GatewayCallMeta(
                        request_id=req_id,
                        tenant=tenant,
                        key_id=key_id,
                        requested_model=body.model,
                        stream=body.stream,
                        status_code=429,
                        latency_ms=latency_ms,
                        error_code=code,
                    ),
                )
                return _openai_error_response(
                    429,
                    f"Rate limit exceeded ({code}).",
                    error_type="rate_limit_error",
                    code=code,
                    headers={
                        **rl_headers,
                        "Retry-After": str(max(1, math.ceil(retry_after or 1.0))),
                    },
                )

            # 5. Guardrails (PII redaction, prompt injection detection, request bounds)
            (
                guard_allowed,
                sanitized_req,
                block_reason,
                block_message,
                pii_count,
                injection_flagged,
            ) = _run_guardrails(rt, body)
            if not guard_allowed:
                code = block_reason or "guardrail_blocked"
                msg = block_message or f"Request blocked by gateway guardrails ({code})."
                latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
                await _record_call_meta(
                    rt,
                    GatewayCallMeta(
                        request_id=req_id,
                        tenant=tenant,
                        key_id=key_id,
                        requested_model=body.model,
                        stream=body.stream,
                        status_code=400,
                        latency_ms=latency_ms,
                        pii_redacted_count=pii_count,
                        injection_flagged=injection_flagged,
                        error_code=code,
                    ),
                )
                return _openai_error_response(
                    400,
                    msg,
                    error_type="invalid_request_error",
                    code=code,
                    headers={
                        **rl_headers,
                        "X-Gateway-PII-Redacted": str(pii_count),
                        "X-Gateway-Injection-Flagged": "true" if injection_flagged else "false",
                    },
                )

            # 6. Two-tier exact + semantic cache lookup
            bypass = request.headers.get("x-cache-bypass", "").strip().lower() == "true"
            cache_status, cached_resp, cache_similarity = await _cache_lookup(
                rt.cache,
                sanitized_req,
                bypass=bypass,
                enabled=cfg.cache.enabled,
            )

            if cache_status in ("exact_hit", "semantic_hit") and cached_resp is not None:
                latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
                await _limiter_reconcile(
                    rt.limiter,
                    key_id=key_id,
                    tenant=tenant,
                    estimated_tokens=est_tokens,
                    actual_tokens=0,
                    cost_usd=0.0,
                )
                hit_headers: dict[str, str] = {
                    **rl_headers,
                    "X-Gateway-Cache": cache_status,
                    "X-Gateway-Provider": "cache",
                    "X-Gateway-Model": cached_resp.model,
                    "X-Gateway-Attempts": "0",
                    "X-Gateway-Fallbacks": "0",
                    "X-Gateway-Latency-Ms": f"{latency_ms:.2f}",
                    "X-Gateway-Cost-USD": "0",
                    "X-Gateway-PII-Redacted": str(pii_count),
                    "X-Gateway-Injection-Flagged": "true" if injection_flagged else "false",
                }
                if cache_similarity is not None:
                    hit_headers["X-Gateway-Cache-Similarity"] = f"{cache_similarity:.4f}"
                if body.stream:
                    hit_headers["X-Gateway-TTFT-Ms"] = f"{latency_ms:.2f}"

                await _record_call_meta(
                    rt,
                    GatewayCallMeta(
                        request_id=req_id,
                        tenant=tenant,
                        key_id=key_id,
                        requested_model=sanitized_req.model,
                        routed_provider="cache",
                        actual_model=cached_resp.model,
                        stream=body.stream,
                        cache_status=cache_status,
                        cache_similarity=cache_similarity,
                        fallback_count=0,
                        attempted_providers=[],
                        status_code=200,
                        latency_ms=latency_ms,
                        ttft_ms=latency_ms if body.stream else None,
                        prompt_tokens=0,
                        completion_tokens=0,
                        total_tokens=0,
                        estimated_cost_usd=0.0,
                        pii_redacted_count=pii_count,
                        injection_flagged=injection_flagged,
                    ),
                )

                if not body.stream:
                    return JSONResponse(
                        status_code=200,
                        content=cached_resp.model_dump(mode="json"),
                        headers=hit_headers,
                    )

                include_usage = bool(
                    isinstance(body.stream_options, dict)
                    and body.stream_options.get("include_usage")
                )

                async def _cached_stream() -> AsyncIterator[bytes]:
                    try:
                        async for frame in _build_cached_sse_replay(
                            cached_resp,
                            include_usage=include_usage,
                        ):
                            yield frame
                    finally:
                        _release_slot()

                ownership_transferred = True
                return StreamingResponse(
                    _cached_stream(),
                    status_code=200,
                    media_type="text/event-stream",
                    headers={
                        **hit_headers,
                        "Cache-Control": "no-cache",
                        "X-Accel-Buffering": "no",
                    },
                )

            # 7. Multi-provider routing & failover loop
            raw_candidates = _router_select_candidates(rt.router, sanitized_req.model)
            candidates = [name for name in raw_candidates if name in rt.providers]
            if not candidates:
                latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
                await _record_call_meta(
                    rt,
                    GatewayCallMeta(
                        request_id=req_id,
                        tenant=tenant,
                        key_id=key_id,
                        requested_model=sanitized_req.model,
                        stream=body.stream,
                        cache_status=cache_status,
                        status_code=503,
                        latency_ms=latency_ms,
                        pii_redacted_count=pii_count,
                        injection_flagged=injection_flagged,
                        error_code="all_providers_unavailable",
                    ),
                )
                return _openai_error_response(
                    503,
                    f"All upstream providers are unavailable for model '{sanitized_req.model}'.",
                    error_type="gateway_error",
                    code="all_providers_unavailable",
                    headers={
                        **rl_headers,
                        "X-Gateway-Cache": cache_status,
                        "X-Gateway-Attempts": "0",
                        "X-Gateway-Fallbacks": "0",
                    },
                )

            attempted_providers: list[str] = []
            fallback_count = 0
            last_status = 502
            last_error_code = "upstream_error"
            last_error_msg = "Upstream provider failed."
            last_retry_after: float | None = None
            timeout_sec = cfg.server.request_timeout_seconds

            for idx, provider_name in enumerate(candidates):
                provider = rt.providers[provider_name]
                provider_cfg = _get_provider_config(rt, provider_name, provider)
                breaker = _get_breaker(rt.breakers, provider_name)
                attempted_providers.append(provider_name)
                attempt_start = time.perf_counter()

                if not body.stream:
                    try:
                        raw_res = await asyncio.wait_for(
                            provider.complete(sanitized_req, request_id=req_id),
                            timeout=timeout_sec,
                        )
                    except Exception as exc:
                        status_code, err_code, err_msg, retryable, exc_retry_after = (
                            _classify_upstream_error(exc, cfg.routing.retry_on_statuses)
                        )
                        if status_code >= 500 or status_code == 429 or retryable:
                            _breaker_record_failure(breaker, err_msg)
                        last_status = status_code
                        last_error_code = err_code
                        last_error_msg = err_msg
                        last_retry_after = exc_retry_after
                        if retryable and idx + 1 < len(candidates):
                            fallback_count += 1
                            continue
                        break

                    attempt_latency_ms = round((time.perf_counter() - attempt_start) * 1000.0, 2)
                    total_latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
                    default_actual_model = (
                        provider_cfg.resolve_model(sanitized_req.model)
                        if provider_cfg is not None
                        else sanitized_req.model
                    )
                    resp_obj = _coerce_completion_response(raw_res, default_actual_model)
                    actual_model = str(
                        getattr(raw_res, "actual_model", None)
                        or resp_obj.model
                        or default_actual_model
                    )
                    prompt_tokens = max(0, int(resp_obj.usage.prompt_tokens))
                    completion_tokens = max(0, int(resp_obj.usage.completion_tokens))
                    total_tokens = max(
                        0,
                        int(resp_obj.usage.total_tokens) or (prompt_tokens + completion_tokens),
                    )
                    cost_usd = _estimate_cost_usd(
                        provider, provider_cfg, prompt_tokens, completion_tokens
                    )

                    _breaker_record_success(breaker, attempt_latency_ms)
                    _router_record_latency(rt.router, provider_name, attempt_latency_ms)
                    if not bypass:
                        await _cache_store(
                            rt.cache,
                            sanitized_req,
                            resp_obj,
                            enabled=cfg.cache.enabled,
                        )
                    await _limiter_reconcile(
                        rt.limiter,
                        key_id=key_id,
                        tenant=tenant,
                        estimated_tokens=est_tokens,
                        actual_tokens=total_tokens,
                        cost_usd=cost_usd,
                    )
                    await _record_call_meta(
                        rt,
                        GatewayCallMeta(
                            request_id=req_id,
                            tenant=tenant,
                            key_id=key_id,
                            requested_model=sanitized_req.model,
                            routed_provider=provider_name,
                            actual_model=actual_model,
                            stream=False,
                            cache_status=cache_status,
                            fallback_count=fallback_count,
                            attempted_providers=list(attempted_providers),
                            status_code=200,
                            latency_ms=total_latency_ms,
                            prompt_tokens=prompt_tokens,
                            completion_tokens=completion_tokens,
                            total_tokens=total_tokens,
                            estimated_cost_usd=cost_usd,
                            pii_redacted_count=pii_count,
                            injection_flagged=injection_flagged,
                        ),
                    )
                    return JSONResponse(
                        status_code=200,
                        content=resp_obj.model_dump(mode="json"),
                        headers={
                            **rl_headers,
                            "X-Gateway-Provider": provider_name,
                            "X-Gateway-Model": actual_model,
                            "X-Gateway-Cache": cache_status,
                            "X-Gateway-Attempts": str(len(attempted_providers)),
                            "X-Gateway-Fallbacks": str(fallback_count),
                            "X-Gateway-Latency-Ms": f"{total_latency_ms:.2f}",
                            "X-Gateway-Cost-USD": _format_cost_header(cost_usd),
                            "X-Gateway-PII-Redacted": str(pii_count),
                            "X-Gateway-Injection-Flagged": "true" if injection_flagged else "false",
                        },
                    )

                # Streaming: pull first chunk before HTTP 200 for transparent failover
                stream_iter: Any = None
                try:
                    raw_stream = provider.stream(sanitized_req, request_id=req_id)
                    stream_iter = await _maybe_await(raw_stream)
                    first_raw = await asyncio.wait_for(anext(stream_iter), timeout=timeout_sec)
                except StopAsyncIteration:
                    await _close_async_iter(stream_iter)
                    err_msg = f"Provider '{provider_name}' returned an empty SSE stream."
                    _breaker_record_failure(breaker, err_msg)
                    last_status = 502
                    last_error_code = "empty_upstream_stream"
                    last_error_msg = err_msg
                    last_retry_after = None
                    if 502 in cfg.routing.retry_on_statuses and idx + 1 < len(candidates):
                        fallback_count += 1
                        continue
                    break
                except Exception as exc:
                    await _close_async_iter(stream_iter)
                    status_code, err_code, err_msg, retryable, exc_retry_after = (
                        _classify_upstream_error(exc, cfg.routing.retry_on_statuses)
                    )
                    if status_code >= 500 or status_code == 429 or retryable:
                        _breaker_record_failure(breaker, err_msg)
                    last_status = status_code
                    last_error_code = err_code
                    last_error_msg = err_msg
                    last_retry_after = exc_retry_after
                    if retryable and idx + 1 < len(candidates):
                        fallback_count += 1
                        continue
                    break

                # First chunk succeeded — commit HTTP 200 SSE stream!
                ttft_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
                first_bytes = _normalize_sse_bytes(first_raw)
                acc = _StreamAccumulator()
                acc.feed(first_bytes)
                resolved_model = (
                    acc.model
                    or (
                        provider_cfg.resolve_model(sanitized_req.model)
                        if provider_cfg is not None
                        else sanitized_req.model
                    )
                )
                stream_headers = {
                    **rl_headers,
                    "X-Gateway-Provider": provider_name,
                    "X-Gateway-Model": resolved_model,
                    "X-Gateway-Cache": cache_status,
                    "X-Gateway-Attempts": str(len(attempted_providers)),
                    "X-Gateway-Fallbacks": str(fallback_count),
                    "X-Gateway-TTFT-Ms": f"{ttft_ms:.2f}",
                    "X-Gateway-PII-Redacted": str(pii_count),
                    "X-Gateway-Injection-Flagged": "true" if injection_flagged else "false",
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                }
                attempts_snapshot = list(attempted_providers)
                fallbacks_snapshot = fallback_count

                async def _live_stream(
                    _stream_iter: Any = stream_iter,
                    _first_bytes: bytes = first_bytes,
                    _acc: _StreamAccumulator = acc,
                    _provider_name: str = provider_name,
                    _provider: Any = provider,
                    _provider_cfg: ProviderConfig | None = provider_cfg,
                    _breaker: Any = breaker,
                    _resolved_model: str = resolved_model,
                    _attempt_start: float = attempt_start,
                    _ttft_ms: float = ttft_ms,
                    _attempts: list[str] = attempts_snapshot,
                    _fallbacks: int = fallbacks_snapshot,
                ) -> AsyncIterator[bytes]:
                    stream_exc: Exception | None = None
                    completed_cleanly = False
                    try:
                        yield _first_bytes
                        async for raw_chunk in _stream_iter:
                            chunk_bytes = _normalize_sse_bytes(raw_chunk)
                            _acc.feed(chunk_bytes)
                            yield chunk_bytes
                        _acc.flush()
                        if not _acc.saw_done:
                            yield b"data: [DONE]\n\n"
                        completed_cleanly = True
                    except Exception as exc:
                        stream_exc = exc
                        err_payload = {
                            "error": {
                                "message": _redact_secrets(f"Stream interrupted: {exc}"),
                                "type": "gateway_error",
                                "code": "stream_interrupted",
                            }
                        }
                        yield f"data: {json.dumps(err_payload, ensure_ascii=False)}\n\n".encode()
                        yield b"data: [DONE]\n\n"
                    finally:
                        await _close_async_iter(_stream_iter)
                        total_latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
                        attempt_latency_ms = round(
                            (time.perf_counter() - _attempt_start) * 1000.0, 2
                        )
                        actual_model = _acc.model or _resolved_model

                        if completed_cleanly:
                            _breaker_record_success(_breaker, attempt_latency_ms)
                            _router_record_latency(rt.router, _provider_name, attempt_latency_ms)
                            assembled_text = "".join(_acc.text_parts)
                            p_tokens = _acc.prompt_tokens
                            c_tokens = _acc.completion_tokens
                            t_tokens = _acc.total_tokens
                            if t_tokens == 0 and p_tokens == 0 and c_tokens == 0:
                                p_tokens = est_tokens
                                c_tokens = (
                                    max(1, (len(assembled_text) + 3) // 4)
                                    if assembled_text
                                    else 0
                                )
                                t_tokens = p_tokens + c_tokens
                            elif t_tokens == 0:
                                t_tokens = p_tokens + c_tokens
                            cost_usd = _estimate_cost_usd(
                                _provider, _provider_cfg, p_tokens, c_tokens
                            )
                            await _limiter_reconcile(
                                rt.limiter,
                                key_id=key_id,
                                tenant=tenant,
                                estimated_tokens=est_tokens,
                                actual_tokens=t_tokens,
                                cost_usd=cost_usd,
                            )
                            if (
                                cfg.cache.enabled
                                and cfg.cache.cache_streaming
                                and not bypass
                                and assembled_text
                            ):
                                cached_obj = ChatCompletionResponse(
                                    id=_acc.chunk_id or f"chatcmpl-{uuid4().hex[:12]}",
                                    created=_acc.created or int(time.time()),
                                    model=actual_model,
                                    choices=[
                                        ChatCompletionChoice(
                                            index=0,
                                            message=ChatMessage(
                                                role="assistant",
                                                content=assembled_text,
                                            ),
                                            finish_reason=_acc.finish_reason or "stop",
                                        )
                                    ],
                                    usage=UsageInfo(
                                        prompt_tokens=p_tokens,
                                        completion_tokens=c_tokens,
                                        total_tokens=t_tokens,
                                    ),
                                )
                                await _cache_store(
                                    rt.cache,
                                    sanitized_req,
                                    cached_obj,
                                    enabled=cfg.cache.enabled,
                                )
                            await _record_call_meta(
                                rt,
                                GatewayCallMeta(
                                    request_id=req_id,
                                    tenant=tenant,
                                    key_id=key_id,
                                    requested_model=sanitized_req.model,
                                    routed_provider=_provider_name,
                                    actual_model=actual_model,
                                    stream=True,
                                    cache_status=cache_status,
                                    fallback_count=_fallbacks,
                                    attempted_providers=_attempts,
                                    status_code=200,
                                    latency_ms=total_latency_ms,
                                    ttft_ms=_ttft_ms,
                                    prompt_tokens=p_tokens,
                                    completion_tokens=c_tokens,
                                    total_tokens=t_tokens,
                                    estimated_cost_usd=cost_usd,
                                    pii_redacted_count=pii_count,
                                    injection_flagged=injection_flagged,
                                ),
                            )
                        elif stream_exc is not None:
                            s_code, s_err_code, s_err_msg, _, _ = _classify_upstream_error(
                                stream_exc, cfg.routing.retry_on_statuses
                            )
                            _breaker_record_failure(_breaker, s_err_msg)
                            await _record_call_meta(
                                rt,
                                GatewayCallMeta(
                                    request_id=req_id,
                                    tenant=tenant,
                                    key_id=key_id,
                                    requested_model=sanitized_req.model,
                                    routed_provider=_provider_name,
                                    actual_model=actual_model,
                                    stream=True,
                                    cache_status=cache_status,
                                    fallback_count=_fallbacks,
                                    attempted_providers=_attempts,
                                    status_code=s_code,
                                    latency_ms=total_latency_ms,
                                    ttft_ms=_ttft_ms,
                                    pii_redacted_count=pii_count,
                                    injection_flagged=injection_flagged,
                                    error_code=s_err_code,
                                ),
                            )
                        else:
                            await _record_call_meta(
                                rt,
                                GatewayCallMeta(
                                    request_id=req_id,
                                    tenant=tenant,
                                    key_id=key_id,
                                    requested_model=sanitized_req.model,
                                    routed_provider=_provider_name,
                                    actual_model=actual_model,
                                    stream=True,
                                    cache_status=cache_status,
                                    fallback_count=_fallbacks,
                                    attempted_providers=_attempts,
                                    status_code=499,
                                    latency_ms=total_latency_ms,
                                    ttft_ms=_ttft_ms,
                                    pii_redacted_count=pii_count,
                                    injection_flagged=injection_flagged,
                                    error_code="client_disconnected",
                                ),
                            )
                        _release_slot()

                ownership_transferred = True
                return StreamingResponse(
                    _live_stream(),
                    status_code=200,
                    media_type="text/event-stream",
                    headers=stream_headers,
                )

            # All candidates failed or non-retryable upstream error
            total_latency_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
            await _record_call_meta(
                rt,
                GatewayCallMeta(
                    request_id=req_id,
                    tenant=tenant,
                    key_id=key_id,
                    requested_model=sanitized_req.model,
                    routed_provider=attempted_providers[-1] if attempted_providers else "",
                    stream=body.stream,
                    cache_status=cache_status,
                    fallback_count=fallback_count,
                    attempted_providers=list(attempted_providers),
                    status_code=last_status,
                    latency_ms=total_latency_ms,
                    pii_redacted_count=pii_count,
                    injection_flagged=injection_flagged,
                    error_code=last_error_code,
                ),
            )
            err_headers = {
                **rl_headers,
                "X-Gateway-Cache": cache_status,
                "X-Gateway-Attempts": str(len(attempted_providers)),
                "X-Gateway-Fallbacks": str(fallback_count),
                "X-Gateway-Latency-Ms": f"{total_latency_ms:.2f}",
            }
            if last_status == 429 and last_retry_after is not None:
                err_headers["Retry-After"] = str(max(1, math.ceil(last_retry_after)))
            return _openai_error_response(
                last_status,
                last_error_msg,
                error_type="gateway_error",
                code=last_error_code,
                headers=err_headers,
            )
        finally:
            if not ownership_transferred:
                _release_slot()

    app.add_api_route("/v1/chat/completions", chat_completions, methods=["POST"])
    app.add_api_route("/chat/completions", chat_completions, methods=["POST"])

    @app.get("/v1/models")
    async def list_models() -> dict[str, Any]:
        created_ts = int(time.time())
        seen: dict[str, str] = {}
        for alias in rt.config.routing.model_routes:
            seen.setdefault(alias, "llmgateway")
        for p_cfg in rt.config.providers:
            if not p_cfg.enabled:
                continue
            seen.setdefault(p_cfg.default_model, p_cfg.name)
            for req_alias, mapped_model in p_cfg.model_map.items():
                seen.setdefault(req_alias, p_cfg.name)
                seen.setdefault(mapped_model, p_cfg.name)
        return {
            "object": "list",
            "data": [
                {
                    "id": model_id,
                    "object": "model",
                    "created": created_ts,
                    "owned_by": owner,
                }
                for model_id, owner in seen.items()
            ],
        }

    async def health_check() -> JSONResponse:
        status_code, payload = _compute_health_summary(rt)
        return JSONResponse(status_code=status_code, content=payload)

    app.add_api_route("/api/health", health_check, methods=["GET"])
    app.add_api_route("/health", health_check, methods=["GET"])

    @app.get("/metrics")
    async def prometheus_metrics() -> Response:
        if not rt.config.observability.prometheus_enabled:
            return _openai_error_response(
                404,
                "Prometheus metrics endpoint is disabled.",
                error_type="gateway_error",
                code="metrics_disabled",
            )
        body_text = _render_prometheus_metrics(rt)
        return Response(
            content=body_text,
            status_code=200,
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.get("/admin/overview", response_model=GatewayOverviewSnapshot)
    async def admin_overview(request: Request) -> Response:
        auth_err = _authorize_admin(request, rt)
        if auth_err is not None:
            return auth_err
        snapshot = _build_overview_snapshot(rt)
        return JSONResponse(status_code=200, content=snapshot.model_dump(mode="json"))

    @app.post("/admin/circuit-breakers/{provider}/reset")
    async def admin_reset_breaker(provider: str, request: Request) -> Response:
        auth_err = _authorize_admin(request, rt)
        if auth_err is not None:
            return auth_err
        p_cfg = _get_provider_config(rt, provider)
        if p_cfg is None:
            return _openai_error_response(
                404,
                f"Provider '{provider}' not found.",
                error_type="invalid_request_error",
                code="provider_not_found",
            )
        breaker = _get_breaker(rt.breakers, provider)
        _breaker_reset(breaker)
        snapshot = _build_provider_snapshot(rt, p_cfg)
        return JSONResponse(status_code=200, content=snapshot.model_dump(mode="json"))

    @app.post("/admin/circuit-breakers/{provider}/trip")
    async def admin_trip_breaker(provider: str, request: Request) -> Response:
        auth_err = _authorize_admin(request, rt)
        if auth_err is not None:
            return auth_err
        p_cfg = _get_provider_config(rt, provider)
        if p_cfg is None:
            return _openai_error_response(
                404,
                f"Provider '{provider}' not found.",
                error_type="invalid_request_error",
                code="provider_not_found",
            )
        breaker = _get_breaker(rt.breakers, provider)
        _breaker_trip(breaker, reason="manual_admin_trip")
        snapshot = _build_provider_snapshot(rt, p_cfg)
        return JSONResponse(status_code=200, content=snapshot.model_dump(mode="json"))

    @app.post("/admin/cache/clear")
    async def admin_clear_cache(request: Request) -> Response:
        auth_err = _authorize_admin(request, rt)
        if auth_err is not None:
            return auth_err
        cleared = await _cache_clear(rt.cache)
        return JSONResponse(status_code=200, content={"cleared_entries": cleared})

    async def dashboard() -> HTMLResponse:
        html = DASHBOARD_HTML_PATH.read_text(encoding="utf-8")
        return HTMLResponse(content=html, status_code=200)

    app.add_api_route("/", dashboard, methods=["GET"])
    app.add_api_route("/dashboard", dashboard, methods=["GET"])

    return app
