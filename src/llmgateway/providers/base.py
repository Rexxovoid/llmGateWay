"""Shared provider abstractions, error taxonomy, token/cost helpers, and TLS cache."""

from __future__ import annotations

import json
import math
import ssl
from collections.abc import AsyncIterator, Sequence
from functools import lru_cache
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from llmgateway.config import ProviderConfig
from llmgateway.models import ChatCompletionRequest, ChatMessage


class UpstreamError(Exception):
    """Structured error raised when an upstream LLM provider call fails."""

    def __init__(
        self,
        status_code: int,
        error_code: str,
        detail: str,
        retryable: bool = False,
        provider_name: str = "",
    ) -> None:
        self.status_code = int(status_code)
        self.error_code = error_code
        self.detail = detail
        self.retryable = bool(retryable)
        self.provider_name = provider_name
        prefix = provider_name or "upstream"
        super().__init__(f"[{prefix}] {self.status_code} {error_code}: {detail}")


class ProviderCallResult(BaseModel):
    """Normalized result returned by a non-streaming upstream provider call."""

    model_config = ConfigDict(extra="ignore")

    response: dict[str, Any]
    provider_name: str
    actual_model: str
    latency_ms: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0


class StreamChunkEvent(BaseModel):
    """Single real-time SSE chunk emitted by a streaming upstream provider."""

    model_config = ConfigDict(extra="ignore")

    sse_line: str
    is_first_token: bool = False
    is_done: bool = False
    content_delta: str = ""
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


def estimate_cost_usd(
    config: ProviderConfig,
    prompt_tokens: int,
    completion_tokens: int,
) -> float:
    """Estimate USD cost for a call from provider per-1M token pricing."""
    safe_prompt = max(0, int(prompt_tokens))
    safe_completion = max(0, int(completion_tokens))
    cost = (
        safe_prompt * config.input_cost_per_1m_usd
        + safe_completion * config.output_cost_per_1m_usd
    ) / 1_000_000.0
    return round(cost, 8)


def _is_cjk_char(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0x3000 <= code <= 0x303F
        or 0xFF00 <= code <= 0xFFEF
    )


def estimate_tokens(text: str) -> int:
    """Lightweight Chinese/English token estimator without external tokenizer deps."""
    if not text or not text.strip():
        return 0
    cjk_count = sum(1 for ch in text if _is_cjk_char(ch))
    other_count = len(text) - cjk_count
    estimated = math.ceil(cjk_count * 0.85 + other_count / 4.0)
    return max(1, estimated)


def extract_text_from_content(content: Any) -> str:
    """Extract plain text from OpenAI string or multimodal list message content."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text_val = item.get("text")
                if isinstance(text_val, str):
                    parts.append(text_val)
        return "\n".join(parts)
    try:
        return json.dumps(content, ensure_ascii=False)
    except TypeError:
        return str(content)


def estimate_messages_tokens(
    messages: Sequence[ChatMessage],
    tools: list[dict[str, Any]] | None = None,
) -> int:
    """Estimate prompt token count across chat messages and optional tool schemas."""
    total = 2
    for msg in messages:
        total += 4
        text = extract_text_from_content(msg.content)
        if text:
            total += estimate_tokens(text)
        if msg.tool_calls:
            total += estimate_tokens(json.dumps(msg.tool_calls, ensure_ascii=False))
    if tools:
        total += estimate_tokens(json.dumps(tools, ensure_ascii=False))
    return total


@lru_cache(maxsize=1)
def _cached_default_ssl_context() -> ssl.SSLContext:
    """Cache the default SSL context so Windows cert store loading never repeats."""
    return ssl.create_default_context()


def resolve_httpx_verify(verify_tls: bool, base_url: str = "") -> ssl.SSLContext | bool:
    """Resolve httpx `verify` parameter without blocking Windows asyncio event loops.

    Returns `False` for plain `http://` URLs or when `verify_tls` is disabled;
    returns a process-wide cached `ssl.SSLContext` for HTTPS endpoints.
    """
    if not verify_tls:
        return False
    normalized = base_url.strip().lower()
    if normalized.startswith("http://"):
        return False
    return _cached_default_ssl_context()


@runtime_checkable
class BaseProvider(Protocol):
    """Protocol implemented by all upstream LLM providers."""

    config: ProviderConfig

    async def complete(
        self,
        request: ChatCompletionRequest,
        request_id: str | None = None,
    ) -> ProviderCallResult:
        """Execute a non-streaming chat completion request."""
        ...

    def stream(
        self,
        request: ChatCompletionRequest,
        request_id: str | None = None,
    ) -> AsyncIterator[StreamChunkEvent]:
        """Execute a streaming chat completion request yielding SSE events."""
        ...

    async def aclose(self) -> None:
        """Release underlying network pools or resources."""
        ...
