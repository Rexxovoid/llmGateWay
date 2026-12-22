"""OpenAI & DeepSeek-compatible async HTTP upstream provider."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from llmgateway.config import ProviderConfig
from llmgateway.models import ChatCompletionRequest
from llmgateway.providers.base import (
    ProviderCallResult,
    StreamChunkEvent,
    UpstreamError,
    estimate_cost_usd,
    estimate_messages_tokens,
    estimate_tokens,
    extract_text_from_content,
    resolve_httpx_verify,
)

_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})

_STATUS_ERROR_CODES: dict[int, str] = {
    400: "upstream_bad_request",
    401: "upstream_unauthorized",
    403: "upstream_forbidden",
    404: "upstream_not_found",
    408: "upstream_request_timeout",
    422: "upstream_unprocessable_entity",
    429: "upstream_rate_limited",
    500: "upstream_internal_error",
    502: "upstream_bad_gateway",
    503: "upstream_service_unavailable",
    504: "upstream_gateway_timeout",
}


def _safe_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _build_endpoint_url(base_url: str, chat_path: str) -> str:
    base = base_url.rstrip("/")
    path = chat_path if chat_path.startswith("/") else f"/{chat_path}"
    if base.endswith("/v1") and path.startswith("/v1/"):
        path = path[3:]
    return f"{base}{path}"


class OpenAICompatibleProvider:
    """Async HTTP provider for OpenAI, DeepSeek, vLLM, and compatible chat APIs."""

    def __init__(
        self,
        config: ProviderConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self._api_key = config.resolve_api_key()
        self._endpoint_url = _build_endpoint_url(config.base_url, config.chat_path)

        headers: dict[str, str] = {"Content-Type": "application/json"}
        headers.update(config.extra_headers)
        lower_keys = {k.lower() for k in headers}
        if self._api_key and "authorization" not in lower_keys:
            headers["Authorization"] = f"Bearer {self._api_key}"

        timeout = httpx.Timeout(
            timeout=config.timeout_seconds,
            connect=min(10.0, config.timeout_seconds),
        )
        limits = httpx.Limits(
            max_connections=200,
            max_keepalive_connections=50,
            keepalive_expiry=30.0,
        )
        verify = resolve_httpx_verify(config.verify_tls, config.base_url)

        self._client = httpx.AsyncClient(
            headers=headers,
            timeout=timeout,
            limits=limits,
            verify=verify,
            transport=transport,
        )

    def __repr__(self) -> str:
        return (
            f"OpenAICompatibleProvider(name={self.config.name!r}, "
            f"endpoint={self._endpoint_url!r})"
        )

    def _build_payload(
        self,
        request: ChatCompletionRequest,
        *,
        stream: bool,
    ) -> tuple[dict[str, Any], str]:
        """Serialize request preserving DeepSeek/OpenAI extra fields and model alias mapping."""
        payload = request.model_dump(exclude_none=True)
        actual_model = self.config.resolve_model(request.model)
        payload["model"] = actual_model
        payload["stream"] = stream

        if stream:
            existing_opts = payload.get("stream_options")
            if existing_opts is None:
                payload["stream_options"] = {"include_usage": True}
            elif isinstance(existing_opts, dict) and "include_usage" not in existing_opts:
                payload["stream_options"] = {**existing_opts, "include_usage": True}
        else:
            payload.pop("stream_options", None)

        return payload, actual_model

    def _request_headers(self, request_id: str | None, *, stream: bool) -> dict[str, str]:
        headers: dict[str, str] = {}
        if request_id:
            headers["X-Request-ID"] = request_id
        if stream:
            headers["Accept"] = "text/event-stream"
        return headers

    def _scrub_secrets(self, text: str) -> str:
        if self._api_key and self._api_key in text:
            return text.replace(self._api_key, "[REDACTED]")
        return text

    def _build_http_error(
        self,
        status_code: int,
        body: bytes,
        reason_phrase: str = "",
    ) -> UpstreamError:
        retryable = status_code in _RETRYABLE_STATUS_CODES or status_code >= 500
        error_code = _STATUS_ERROR_CODES.get(
            status_code,
            "upstream_server_error" if status_code >= 500 else "upstream_client_error",
        )
        detail = ""
        if body:
            text = body.decode("utf-8", errors="replace").strip()
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                detail = text[:500]
            else:
                if isinstance(parsed, dict):
                    err_obj = parsed.get("error")
                    if isinstance(err_obj, dict) and err_obj.get("message"):
                        detail = str(err_obj["message"])[:500]
                    elif parsed.get("detail"):
                        detail = str(parsed["detail"])[:500]
                    elif parsed.get("message"):
                        detail = str(parsed["message"])[:500]
                    else:
                        detail = text[:500]
                else:
                    detail = text[:500]
        if not detail:
            detail = reason_phrase or f"HTTP {status_code}"
        detail = self._scrub_secrets(detail)
        return UpstreamError(
            status_code=status_code,
            error_code=error_code,
            detail=detail,
            retryable=retryable,
            provider_name=self.config.name,
        )

    def _translate_network_error(self, exc: httpx.HTTPError) -> UpstreamError:
        detail = self._scrub_secrets(str(exc) or exc.__class__.__name__)
        if isinstance(exc, httpx.TimeoutException):
            return UpstreamError(
                status_code=504,
                error_code="upstream_timeout",
                detail=f"Upstream request timed out: {detail}",
                retryable=True,
                provider_name=self.config.name,
            )
        if isinstance(exc, (httpx.ConnectError, httpx.NetworkError, httpx.RemoteProtocolError)):
            return UpstreamError(
                status_code=502,
                error_code="upstream_connection_error",
                detail=f"Upstream connection error: {detail}",
                retryable=True,
                provider_name=self.config.name,
            )
        return UpstreamError(
            status_code=502,
            error_code="upstream_http_error",
            detail=f"Upstream HTTP error: {detail}",
            retryable=True,
            provider_name=self.config.name,
        )

    def _extract_completion_usage(
        self,
        request: ChatCompletionRequest,
        data: dict[str, Any],
    ) -> tuple[int, int, int]:
        usage = data.get("usage")
        if isinstance(usage, dict) and (
            "prompt_tokens" in usage or "completion_tokens" in usage
        ):
            prompt_tokens = _safe_int(usage.get("prompt_tokens")) or 0
            completion_tokens = _safe_int(usage.get("completion_tokens")) or 0
            total_tokens = _safe_int(usage.get("total_tokens"))
            if total_tokens is None or (
                total_tokens == 0 and (prompt_tokens > 0 or completion_tokens > 0)
            ):
                total_tokens = prompt_tokens + completion_tokens
            return prompt_tokens, completion_tokens, total_tokens

        prompt_tokens = estimate_messages_tokens(request.messages, request.tools)
        completion_text_parts: list[str] = []
        choices = data.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                message = choice.get("message")
                if not isinstance(message, dict):
                    continue
                content = extract_text_from_content(message.get("content"))
                if content:
                    completion_text_parts.append(content)
                tool_calls = message.get("tool_calls")
                if tool_calls:
                    completion_text_parts.append(json.dumps(tool_calls, ensure_ascii=False))
        completion_tokens = estimate_tokens("\n".join(completion_text_parts))
        return prompt_tokens, completion_tokens, prompt_tokens + completion_tokens

    async def complete(
        self,
        request: ChatCompletionRequest,
        request_id: str | None = None,
    ) -> ProviderCallResult:
        """Execute a non-streaming chat completion request."""
        payload, resolved_model = self._build_payload(request, stream=False)
        headers = self._request_headers(request_id, stream=False)
        started = time.perf_counter()

        try:
            response = await self._client.post(
                self._endpoint_url,
                json=payload,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise self._translate_network_error(exc) from exc

        latency_ms = round((time.perf_counter() - started) * 1000.0, 3)

        if response.status_code != 200:
            raise self._build_http_error(
                response.status_code,
                response.content,
                response.reason_phrase,
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise UpstreamError(
                status_code=502,
                error_code="upstream_invalid_json",
                detail="Upstream returned invalid JSON body",
                retryable=True,
                provider_name=self.config.name,
            ) from exc

        if not isinstance(data, dict):
            raise UpstreamError(
                status_code=502,
                error_code="upstream_invalid_response",
                detail="Upstream returned non-object JSON payload",
                retryable=True,
                provider_name=self.config.name,
            )

        prompt_tokens, completion_tokens, total_tokens = self._extract_completion_usage(
            request,
            data,
        )
        actual_model = str(data.get("model") or resolved_model)
        cost_usd = estimate_cost_usd(self.config, prompt_tokens, completion_tokens)

        return ProviderCallResult(
            response=data,
            provider_name=self.config.name,
            actual_model=actual_model,
            latency_ms=latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            estimated_cost_usd=cost_usd,
        )

    async def stream(
        self,
        request: ChatCompletionRequest,
        request_id: str | None = None,
    ) -> AsyncIterator[StreamChunkEvent]:
        """Stream SSE chunks from upstream in real time without buffering."""
        payload, _ = self._build_payload(request, stream=True)
        headers = self._request_headers(request_id, stream=True)

        seen_first_token = False
        seen_done = False

        try:
            async with self._client.stream(
                "POST",
                self._endpoint_url,
                json=payload,
                headers=headers,
            ) as response:
                if response.status_code != 200:
                    body = await response.aread()
                    raise self._build_http_error(
                        response.status_code,
                        body,
                        response.reason_phrase,
                    )

                async for raw_line in response.aiter_lines():
                    line = raw_line.rstrip("\r")
                    if not line.startswith("data:"):
                        continue

                    data_str = line[5:].strip()
                    sse_line = f"data: {data_str}\n\n"

                    if data_str == "[DONE]":
                        seen_done = True
                        yield StreamChunkEvent(sse_line=sse_line, is_done=True)
                        return

                    content_delta = ""
                    has_meaningful_delta = False
                    prompt_tokens: int | None = None
                    completion_tokens: int | None = None
                    total_tokens: int | None = None

                    try:
                        chunk_obj = json.loads(data_str)
                    except json.JSONDecodeError:
                        yield StreamChunkEvent(sse_line=sse_line)
                        continue

                    if isinstance(chunk_obj, dict):
                        choices = chunk_obj.get("choices")
                        if isinstance(choices, list):
                            delta_parts: list[str] = []
                            for choice in choices:
                                if not isinstance(choice, dict):
                                    continue
                                delta = choice.get("delta")
                                if not isinstance(delta, dict):
                                    continue
                                content = delta.get("content")
                                if isinstance(content, str) and content:
                                    delta_parts.append(content)
                                    has_meaningful_delta = True
                                reasoning = delta.get("reasoning_content")
                                if reasoning is None:
                                    reasoning = delta.get("reasoning")
                                if isinstance(reasoning, str) and reasoning:
                                    has_meaningful_delta = True
                                tool_calls = delta.get("tool_calls")
                                if isinstance(tool_calls, list) and len(tool_calls) > 0:
                                    has_meaningful_delta = True
                            content_delta = "".join(delta_parts)

                        usage = chunk_obj.get("usage")
                        if isinstance(usage, dict):
                            prompt_tokens = _safe_int(usage.get("prompt_tokens"))
                            completion_tokens = _safe_int(usage.get("completion_tokens"))
                            total_tokens = _safe_int(usage.get("total_tokens"))
                            if (
                                total_tokens is None
                                and prompt_tokens is not None
                                and completion_tokens is not None
                            ):
                                total_tokens = prompt_tokens + completion_tokens

                    is_first_token = False
                    if has_meaningful_delta and not seen_first_token:
                        seen_first_token = True
                        is_first_token = True

                    yield StreamChunkEvent(
                        sse_line=sse_line,
                        is_first_token=is_first_token,
                        is_done=False,
                        content_delta=content_delta,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        total_tokens=total_tokens,
                    )

                if not seen_done:
                    yield StreamChunkEvent(sse_line="data: [DONE]\n\n", is_done=True)
        except httpx.HTTPError as exc:
            raise self._translate_network_error(exc) from exc

    async def aclose(self) -> None:
        """Close the underlying httpx AsyncClient connection pool."""
        await self._client.aclose()
