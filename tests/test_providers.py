"""Unit tests for upstream LLM providers, token/cost helpers, and ProviderRegistry."""

from __future__ import annotations

import json
import ssl
from typing import Any

import httpx
import pytest

from llmgateway.config import ProviderConfig
from llmgateway.models import ChatCompletionRequest, ChatMessage
from llmgateway.providers import (
    BaseProvider,
    MockEchoProvider,
    OpenAICompatibleProvider,
    ProviderRegistry,
    UpstreamError,
    estimate_cost_usd,
    estimate_tokens,
    resolve_httpx_verify,
)

ORDER_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "query_order",
            "description": "Query order details and logistics by order ID.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "handoff_to_human",
            "description": "Escalate the conversation to a human support specialist.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string"},
                    "priority": {"type": "string"},
                },
                "required": ["reason"],
            },
        },
    },
]


def _fast_mock_config(**overrides: Any) -> ProviderConfig:
    params: dict[str, Any] = {
        "name": "mock-primary",
        "kind": "mock_echo",
        "default_model": "deepseek-chat",
        "mock_latency_ms": 0.0,
        "mock_jitter_ms": 0.0,
        "mock_ttft_ms": 0.0,
        "mock_token_delay_ms": 0.0,
        "mock_fault_rate": 0.0,
        "mock_rate_limit_rate": 0.0,
    }
    params.update(overrides)
    return ProviderConfig(**params)


def _openai_config(**overrides: Any) -> ProviderConfig:
    params: dict[str, Any] = {
        "name": "deepseek-prod",
        "kind": "openai_compatible",
        "base_url": "https://api.deepseek.com",
        "chat_path": "/v1/chat/completions",
        "api_key": "sk-secret-test-key-12345",
        "default_model": "deepseek-chat",
        "model_map": {"gpt-4o-mini": "deepseek-chat", "reasoner": "deepseek-reasoner"},
        "input_cost_per_1m_usd": 0.27,
        "output_cost_per_1m_usd": 1.10,
        "extra_headers": {"X-Custom-Tenant": "orderagent"},
    }
    params.update(overrides)
    return ProviderConfig(**params)


# ---------------------------------------------------------------------------
# Base utilities: cost, token estimator, TLS verify cache
# ---------------------------------------------------------------------------


def test_estimate_cost_usd_precision_and_zero_clamp() -> None:
    cfg = _openai_config(input_cost_per_1m_usd=0.27, output_cost_per_1m_usd=1.10)
    # (1000 * 0.27 + 500 * 1.10) / 1_000_000 = (270 + 550) / 1_000_000 = 0.00082
    assert estimate_cost_usd(cfg, 1000, 500) == 0.00082
    assert estimate_cost_usd(cfg, 0, 0) == 0.0
    assert estimate_cost_usd(cfg, -50, -10) == 0.0


def test_estimate_tokens_cn_and_en() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("   \t\n ") == 0
    assert estimate_tokens("hi") >= 1
    en_tokens = estimate_tokens("Hello world, this is a simple gateway test.")
    cn_tokens = estimate_tokens("你好，请帮我查询订单 DEMO-1001 的最新物流状态。")
    assert 8 <= en_tokens <= 15
    assert 12 <= cn_tokens <= 24


def test_resolve_httpx_verify_caches_ssl_context_and_disables_plain_http() -> None:
    ctx1 = resolve_httpx_verify(True, "https://api.deepseek.com")
    ctx2 = resolve_httpx_verify(True, "https://api.openai.com/v1")
    ctx3 = resolve_httpx_verify(True, "")
    assert isinstance(ctx1, ssl.SSLContext)
    assert ctx1 is ctx2
    assert ctx1 is ctx3

    assert resolve_httpx_verify(True, "http://127.0.0.1:8000") is False
    assert resolve_httpx_verify(True, "HTTP://localhost:9000/v1") is False
    assert resolve_httpx_verify(False, "https://api.deepseek.com") is False


# ---------------------------------------------------------------------------
# OpenAICompatibleProvider tests via httpx.MockTransport
# ---------------------------------------------------------------------------


async def test_openai_compat_complete_forwards_extra_body_and_headers() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-upstream-1",
                "object": "chat.completion",
                "created": 1735000000,
                "model": "deepseek-reasoner",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "已为您核实订单状态。"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 500,
                    "total_tokens": 1500,
                },
            },
        )

    cfg = _openai_config()
    provider = OpenAICompatibleProvider(cfg, transport=httpx.MockTransport(handler))
    assert isinstance(provider, BaseProvider)

    req = ChatCompletionRequest.model_validate(
        {
            "model": "reasoner",
            "messages": [{"role": "user", "content": "请分析故障原因"}],
            "temperature": 0.2,
            "max_tokens": 256,
            "tools": ORDER_TOOLS,
            "tool_choice": "auto",
            "thinking": {"type": "enabled"},
            "reasoning_effort": "high",
        }
    )

    try:
        result = await provider.complete(req, request_id="req-trace-001")
    finally:
        await provider.aclose()

    assert captured["url"] == "https://api.deepseek.com/v1/chat/completions"
    assert captured["headers"]["authorization"] == "Bearer sk-secret-test-key-12345"
    assert captured["headers"]["x-custom-tenant"] == "orderagent"
    assert captured["headers"]["x-request-id"] == "req-trace-001"
    assert captured["body"]["model"] == "deepseek-reasoner"
    assert captured["body"]["stream"] is False
    assert captured["body"]["thinking"] == {"type": "enabled"}
    assert captured["body"]["reasoning_effort"] == "high"
    assert captured["body"]["tools"] == ORDER_TOOLS
    assert "stream_options" not in captured["body"]

    assert result.provider_name == "deepseek-prod"
    assert result.actual_model == "deepseek-reasoner"
    assert result.prompt_tokens == 1000
    assert result.completion_tokens == 500
    assert result.total_tokens == 1500
    assert result.estimated_cost_usd == 0.00082
    assert result.latency_ms >= 0.0
    assert result.response["choices"][0]["message"]["content"] == "已为您核实订单状态。"


async def test_openai_compat_complete_estimates_usage_when_omitted() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-no-usage",
                "object": "chat.completion",
                "created": 1735000000,
                "model": "deepseek-chat",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Hello from upstream!"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    provider = OpenAICompatibleProvider(_openai_config(), transport=httpx.MockTransport(handler))
    req = ChatCompletionRequest(
        model="gpt-4o-mini",
        messages=[ChatMessage(role="user", content="Ping")],
    )
    try:
        result = await provider.complete(req)
    finally:
        await provider.aclose()

    assert result.prompt_tokens > 0
    assert result.completion_tokens > 0
    assert result.total_tokens == result.prompt_tokens + result.completion_tokens
    assert result.estimated_cost_usd > 0.0


def _sse_bytes(chunks: list[dict[str, Any] | str]) -> bytes:
    lines: list[str] = []
    for item in chunks:
        if isinstance(item, str):
            lines.append(item)
        else:
            lines.append(f"data: {json.dumps(item, ensure_ascii=False)}\n\n")
    return "".join(lines).encode()


async def test_openai_compat_stream_sse_first_token_usage_and_done() -> None:
    captured_body: dict[str, Any] = {}

    sse_payload = _sse_bytes(
        [
            ": keep-alive comment\n\n",
            {
                "id": "c1",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": ""},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "c1",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"content": "你好"}, "finish_reason": None}],
            },
            {
                "id": "c1",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"content": "，世界"}, "finish_reason": None}],
            },
            {
                "id": "c1",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            },
            {
                "id": "c1",
                "object": "chat.completion.chunk",
                "choices": [],
                "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
            },
            "data: [DONE]\n\n",
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        captured_body.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=sse_payload,
        )

    provider = OpenAICompatibleProvider(_openai_config(), transport=httpx.MockTransport(handler))
    req = ChatCompletionRequest(
        model="gpt-4o-mini",
        messages=[ChatMessage(role="user", content="打个招呼")],
        stream=True,
    )

    events = []
    try:
        async for ev in provider.stream(req, request_id="req-stream-1"):
            events.append(ev)
    finally:
        await provider.aclose()

    assert captured_body["stream"] is True
    assert captured_body["stream_options"] == {"include_usage": True}

    first_token_indices = [idx for idx, ev in enumerate(events) if ev.is_first_token]
    assert first_token_indices == [1]
    assert "".join(ev.content_delta for ev in events) == "你好，世界"

    usage_events = [ev for ev in events if ev.total_tokens is not None]
    assert len(usage_events) == 1
    assert usage_events[0].prompt_tokens == 20
    assert usage_events[0].completion_tokens == 8
    assert usage_events[0].total_tokens == 28

    assert events[-1].is_done is True
    assert events[-1].sse_line == "data: [DONE]\n\n"


async def test_openai_compat_stream_first_token_on_reasoning_delta() -> None:
    sse_payload = _sse_bytes(
        [
            {
                "id": "c2",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"reasoning_content": "先分析问题"},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "c2",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"content": "结论如下"}, "finish_reason": None}],
            },
            "data: [DONE]\n\n",
        ]
    )

    provider = OpenAICompatibleProvider(
        _openai_config(),
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=sse_payload)),
    )
    req = ChatCompletionRequest(
        model="reasoner",
        messages=[ChatMessage(role="user", content="为什么")],
        stream=True,
    )
    events = []
    try:
        async for ev in provider.stream(req):
            events.append(ev)
    finally:
        await provider.aclose()

    assert [ev.is_first_token for ev in events] == [True, False, False]
    assert events[1].content_delta == "结论如下"
    assert events[-1].is_done is True


async def test_openai_compat_stream_first_token_on_tool_calls_and_v1_url_dedup() -> None:
    captured_urls: list[str] = []
    sse_payload = _sse_bytes(
        [
            {
                "id": "c3",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "query_order", "arguments": ""},
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            },
            "data: [DONE]\n\n",
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        captured_urls.append(str(request.url))
        return httpx.Response(200, content=sse_payload)

    provider = OpenAICompatibleProvider(
        _openai_config(base_url="https://api.deepseek.com/v1", chat_path="/v1/chat/completions"),
        transport=httpx.MockTransport(handler),
    )
    req = ChatCompletionRequest(
        model="gpt-4o-mini",
        messages=[ChatMessage(role="user", content="查订单")],
        stream=True,
    )
    events = []
    try:
        async for ev in provider.stream(req):
            events.append(ev)
    finally:
        await provider.aclose()

    assert captured_urls == ["https://api.deepseek.com/v1/chat/completions"]
    assert [ev.is_first_token for ev in events] == [True, False]
    assert events[-1].is_done is True


@pytest.mark.parametrize(
    ("status_code", "expected_retryable", "expected_code"),
    [
        (429, True, "upstream_rate_limited"),
        (500, True, "upstream_internal_error"),
        (502, True, "upstream_bad_gateway"),
        (503, True, "upstream_service_unavailable"),
        (504, True, "upstream_gateway_timeout"),
        (400, False, "upstream_bad_request"),
        (401, False, "upstream_unauthorized"),
        (403, False, "upstream_forbidden"),
        (404, False, "upstream_not_found"),
    ],
)
async def test_openai_compat_http_error_retryability_and_secret_redaction(
    status_code: int,
    expected_retryable: bool,
    expected_code: str,
) -> None:
    secret = "sk-secret-test-key-12345"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            json={"error": {"message": f"Upstream rejected key {secret}"}},
        )

    provider = OpenAICompatibleProvider(
        _openai_config(api_key=secret),
        transport=httpx.MockTransport(handler),
    )
    assert secret not in repr(provider)

    req = ChatCompletionRequest(
        model="gpt-4o-mini",
        messages=[ChatMessage(role="user", content="test")],
    )
    try:
        with pytest.raises(UpstreamError) as exc_info:
            await provider.complete(req)
    finally:
        await provider.aclose()

    err = exc_info.value
    assert err.status_code == status_code
    assert err.retryable is expected_retryable
    assert err.error_code == expected_code
    assert err.provider_name == "deepseek-prod"
    assert secret not in err.detail
    assert "[REDACTED]" in err.detail


async def test_openai_compat_stream_non_200_and_network_errors() -> None:
    req = ChatCompletionRequest(
        model="gpt-4o-mini",
        messages=[ChatMessage(role="user", content="test")],
        stream=True,
    )

    provider_502 = OpenAICompatibleProvider(
        _openai_config(),
        transport=httpx.MockTransport(lambda _r: httpx.Response(502, text="Bad Gateway")),
    )
    try:
        with pytest.raises(UpstreamError) as exc_502:
            async for _ in provider_502.stream(req):
                pass
    finally:
        await provider_502.aclose()
    assert exc_502.value.status_code == 502
    assert exc_502.value.retryable is True

    def raise_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    provider_timeout = OpenAICompatibleProvider(
        _openai_config(),
        transport=httpx.MockTransport(raise_timeout),
    )
    try:
        with pytest.raises(UpstreamError) as exc_timeout:
            await provider_timeout.complete(req)
    finally:
        await provider_timeout.aclose()
    assert exc_timeout.value.status_code == 504
    assert exc_timeout.value.error_code == "upstream_timeout"
    assert exc_timeout.value.retryable is True

    def raise_connect(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    provider_conn = OpenAICompatibleProvider(
        _openai_config(),
        transport=httpx.MockTransport(raise_connect),
    )
    try:
        with pytest.raises(UpstreamError) as exc_conn:
            async for _ in provider_conn.stream(req):
                pass
    finally:
        await provider_conn.aclose()
    assert exc_conn.value.status_code == 502
    assert exc_conn.value.error_code == "upstream_connection_error"
    assert exc_conn.value.retryable is True


# ---------------------------------------------------------------------------
# MockEchoProvider tests
# ---------------------------------------------------------------------------


async def test_mock_echo_complete_and_stream_normal_and_thermal_safety() -> None:
    provider = MockEchoProvider(_fast_mock_config(model_map={"alias": "mock-chat"}), seed=42)
    assert isinstance(provider, BaseProvider)

    thermal_req = ChatCompletionRequest(
        model="alias",
        messages=[ChatMessage(role="user", content="我的耳机充电时非常烫，电池还有点鼓包和焦味")],
    )
    result = await provider.complete(thermal_req)

    assert result.provider_name == "mock-primary"
    assert result.actual_model == "mock-chat"
    assert result.prompt_tokens > 0
    assert result.completion_tokens > 0
    assert result.total_tokens == result.prompt_tokens + result.completion_tokens
    assert result.estimated_cost_usd > 0.0

    content = result.response["choices"][0]["message"]["content"]
    assert "停止使用" in content
    assert "断开电源" in content

    events = [ev async for ev in provider.stream(thermal_req)]
    assert sum(1 for ev in events if ev.is_first_token) == 1
    assert events[0].is_first_token is True
    assert events[-1].is_done is True
    assert events[-1].sse_line == "data: [DONE]\n\n"
    usage_event = events[-2]
    assert usage_event.prompt_tokens is not None and usage_event.prompt_tokens > 0
    assert usage_event.completion_tokens is not None and usage_event.completion_tokens > 0
    assert usage_event.total_tokens == usage_event.prompt_tokens + usage_event.completion_tokens

    streamed_text = "".join(ev.content_delta for ev in events)
    assert streamed_text == content
    for ev in events[:-1]:
        assert ev.sse_line.startswith("data: ")
        assert ev.sse_line.endswith("\n\n")
        parsed = json.loads(ev.sse_line[6:])
        assert parsed["object"] == "chat.completion.chunk"


async def test_mock_echo_json_object_mode_rule_selection() -> None:
    provider = MockEchoProvider(_fast_mock_config(), seed=42)
    req = ChatCompletionRequest(
        model="deepseek-chat",
        response_format={"type": "json_object"},
        messages=[
            ChatMessage(
                role="system",
                content=(
                    "请从候选规则中选择最匹配的规则并返回 JSON (selected_rule_ids, reason): "
                    "RULE-101 蓝牙无声排查; RULE-202 电池发烫鼓包安全停用"
                ),
            ),
            ChatMessage(role="user", content="耳机戴着没声音怎么办？"),
        ],
    )
    result = await provider.complete(req)
    raw = result.response["choices"][0]["message"]["content"]
    parsed = json.loads(raw)

    assert isinstance(parsed, dict)
    assert "selected_rule_ids" in parsed
    assert "RULE-101" in parsed["selected_rule_ids"]
    assert "reason" in parsed
    assert isinstance(parsed["confidence"], float)


async def test_mock_echo_tool_calls_and_post_tool_summary() -> None:
    provider = MockEchoProvider(_fast_mock_config(), seed=42)

    # 1. Order ID cue -> query_order tool call (including unspaced Chinese)
    order_req = ChatCompletionRequest(
        model="deepseek-chat",
        tools=ORDER_TOOLS,
        messages=[ChatMessage(role="user", content="帮我查一下订单DEMO-1001的发货进度")],
    )
    order_res = await provider.complete(order_req)
    choice = order_res.response["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    tool_calls = choice["message"]["tool_calls"]
    assert len(tool_calls) == 1
    assert tool_calls[0]["function"]["name"] == "query_order"
    assert json.loads(tool_calls[0]["function"]["arguments"]) == {"order_id": "DEMO-1001"}

    # Verify streaming tool calls also emits valid OpenAI delta tool_calls
    stream_events = [ev async for ev in provider.stream(order_req)]
    assert stream_events[0].is_first_token is True
    assert stream_events[-1].is_done is True
    streamed_args = ""
    for ev in stream_events[:-1]:
        chunk = json.loads(ev.sse_line[6:])
        for ch in chunk.get("choices", []):
            for tc in ch.get("delta", {}).get("tool_calls", []):
                streamed_args += tc.get("function", {}).get("arguments", "")
    assert json.loads(streamed_args) == {"order_id": "DEMO-1001"}

    # 2. Human handoff cue -> handoff_to_human tool call
    handoff_req = ChatCompletionRequest(
        model="deepseek-chat",
        tools=ORDER_TOOLS,
        messages=[ChatMessage(role="user", content="这个问题太复杂了，帮我转人工客服")],
    )
    handoff_res = await provider.complete(handoff_req)
    handoff_choice = handoff_res.response["choices"][0]
    assert handoff_choice["finish_reason"] == "tool_calls"
    assert handoff_choice["message"]["tool_calls"][0]["function"]["name"] == "handoff_to_human"
    handoff_args = json.loads(handoff_choice["message"]["tool_calls"][0]["function"]["arguments"])
    assert "reason" in handoff_args

    # 3. Troubleshooting cue without order ID or handoff -> normal text reply (no tool call)
    trouble_req = ChatCompletionRequest(
        model="deepseek-chat",
        tools=ORDER_TOOLS,
        messages=[ChatMessage(role="user", content="我的蓝牙耳机左耳没声音了怎么排查？")],
    )
    trouble_res = await provider.complete(trouble_req)
    trouble_choice = trouble_res.response["choices"][0]
    assert trouble_choice["finish_reason"] == "stop"
    assert "tool_calls" not in trouble_choice["message"]
    assert "蓝牙" in trouble_choice["message"]["content"]

    # 4. Latest message is role="tool" -> summarize tool output as assistant reply
    post_tool_req = ChatCompletionRequest(
        model="deepseek-chat",
        tools=ORDER_TOOLS,
        messages=[
            ChatMessage(role="user", content="帮我查一下订单 ORD-2025-99"),
            ChatMessage(
                role="assistant",
                content=None,
                tool_calls=[
                    {
                        "id": "call_abc",
                        "type": "function",
                        "function": {
                            "name": "query_order",
                            "arguments": '{"order_id":"ORD-2025-99"}',
                        },
                    }
                ],
            ),
            ChatMessage(
                role="tool",
                tool_call_id="call_abc",
                content='{"order_id":"ORD-2025-99","status":"已签收","logistics":"顺丰速运"}',
            ),
        ],
    )
    post_res = await provider.complete(post_tool_req)
    post_choice = post_res.response["choices"][0]
    assert post_choice["finish_reason"] == "stop"
    assert "tool_calls" not in post_choice["message"]
    assert "ORD-2025-99" in post_choice["message"]["content"]
    assert "已签收" in post_choice["message"]["content"]


async def test_mock_echo_deterministic_fault_and_rate_limit_injection() -> None:
    req = ChatCompletionRequest(
        model="deepseek-chat",
        messages=[ChatMessage(role="user", content="hello")],
    )

    fault_provider = MockEchoProvider(_fast_mock_config(mock_fault_rate=1.0), seed=42)
    with pytest.raises(UpstreamError) as exc_502:
        await fault_provider.complete(req)
    assert exc_502.value.status_code == 502
    assert exc_502.value.error_code == "upstream_bad_gateway"
    assert exc_502.value.retryable is True

    with pytest.raises(UpstreamError) as exc_stream_502:
        async for _ in fault_provider.stream(req):
            pass
    assert exc_stream_502.value.status_code == 502

    rl_provider = MockEchoProvider(_fast_mock_config(mock_rate_limit_rate=1.0), seed=42)
    with pytest.raises(UpstreamError) as exc_429:
        await rl_provider.complete(req)
    assert exc_429.value.status_code == 429
    assert exc_429.value.error_code == "upstream_rate_limited"
    assert exc_429.value.retryable is True

    # Fractional rates with identical seed produce identical fault sequence
    cfg_mixed = _fast_mock_config(mock_rate_limit_rate=0.3, mock_fault_rate=0.3)
    p1 = MockEchoProvider(cfg_mixed, seed=123)
    p2 = MockEchoProvider(cfg_mixed, seed=123)

    async def run_seq(p: MockEchoProvider) -> list[int]:
        codes: list[int] = []
        for _ in range(12):
            try:
                await p.complete(req)
                codes.append(200)
            except UpstreamError as err:
                codes.append(err.status_code)
        return codes

    seq1 = await run_seq(p1)
    seq2 = await run_seq(p2)
    assert seq1 == seq2
    assert 429 in seq1 and 502 in seq1 and 200 in seq1


async def test_mock_echo_honors_latency_and_ttft_without_real_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded_sleeps.append(round(seconds, 6))

    monkeypatch.setattr("llmgateway.providers.mock_echo.asyncio.sleep", fake_sleep)

    provider = MockEchoProvider(
        _fast_mock_config(
            mock_latency_ms=30.0,
            mock_jitter_ms=0.0,
            mock_ttft_ms=15.0,
            mock_token_delay_ms=5.0,
        ),
        seed=42,
    )
    req = ChatCompletionRequest(
        model="deepseek-chat",
        messages=[ChatMessage(role="user", content="退货政策怎么算？")],
    )

    await provider.complete(req)
    assert recorded_sleeps == [0.03]

    recorded_sleeps.clear()
    events = [ev async for ev in provider.stream(req)]
    assert events[-1].is_done is True
    assert recorded_sleeps[0] == 0.015
    assert all(s == 0.005 for s in recorded_sleeps[1:])
    assert len(recorded_sleeps) > 2


# ---------------------------------------------------------------------------
# ProviderRegistry tests
# ---------------------------------------------------------------------------


async def test_provider_registry_lookup_and_aclose() -> None:
    closed_flags: list[str] = []

    class TrackingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl-reg",
                    "object": "chat.completion",
                    "created": 1735000000,
                    "model": "deepseek-chat",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "ok"},
                            "finish_reason": "stop",
                        }
                    ],
                },
            )

        async def aclose(self) -> None:
            closed_flags.append("openai-primary")

    configs = [
        _openai_config(name="openai-primary"),
        _fast_mock_config(name="mock-fallback"),
    ]
    registry = ProviderRegistry(
        configs,
        transports={"openai-primary": TrackingTransport()},
    )

    assert len(registry) == 2
    assert "openai-primary" in registry
    assert "mock-fallback" in registry
    assert "missing" not in registry

    p_openai = registry.get("openai-primary")
    p_mock = registry.get("mock-fallback")
    assert isinstance(p_openai, OpenAICompatibleProvider)
    assert isinstance(p_mock, MockEchoProvider)
    assert registry.all() == [p_openai, p_mock]

    with pytest.raises(KeyError):
        registry.get("nonexistent")

    req = ChatCompletionRequest(
        model="gpt-4o-mini",
        messages=[ChatMessage(role="user", content="ping")],
    )
    res = await p_openai.complete(req)
    assert res.response["choices"][0]["message"]["content"] == "ok"

    await registry.aclose()
    assert closed_flags == ["openai-primary"]


def test_provider_registry_rejects_duplicate_names() -> None:
    with pytest.raises(ValueError, match="Duplicate provider name"):
        ProviderRegistry([_fast_mock_config(name="dup"), _fast_mock_config(name="dup")])
