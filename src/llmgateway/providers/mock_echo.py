"""High-fidelity offline MockEchoProvider for gateway stress tests and OrderAgent integration."""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from llmgateway.config import ProviderConfig
from llmgateway.models import ChatCompletionRequest, ChatMessage
from llmgateway.providers.base import (
    ProviderCallResult,
    StreamChunkEvent,
    UpstreamError,
    estimate_cost_usd,
    estimate_messages_tokens,
    estimate_tokens,
    extract_text_from_content,
)

_ORDER_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_])((?:DEMO|ORD)-[A-Za-z0-9_-]+)(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
_RULE_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_])((?:RULE|KB|R)[-_]?\d{1,5})(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_JSON_ID_FIELD_RE = re.compile(r'"(?:rule_id|id)"\s*:\s*"([^"]{1,64})"')

_THERMAL_KEYWORDS = ("烫", "发烫", "过热", "鼓包", "焦味", "冒烟", "烧焦", "起火")
_HANDOFF_KEYWORDS = ("人工", "转人工", "真人客服", "人工客服", "投诉", "handoff")
_AUDIO_TROUBLESHOOT_KEYWORDS = (
    "没声音",
    "无声",
    "杂音",
    "电流声",
    "蓝牙",
    "连不上",
    "断连",
    "耳机",
    "充不进电",
    "充电",
    "降噪",
    "麦克风",
    "配对",
)
_POLICY_KEYWORDS = ("退货", "退款", "换货", "保修", "质保", "七天", "售后", "发票", "运费")
_ORDER_KEYWORDS = ("订单", "物流", "发货", "快递", "单号", "签收")


@dataclass(slots=True)
class _MockReplyPlan:
    content: str | None
    tool_calls: list[dict[str, Any]] | None
    finish_reason: str


def _contains_any(text: str, keywords: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(kw in lowered for kw in keywords)


def _extract_order_id(text: str) -> str | None:
    match = _ORDER_ID_RE.search(text)
    if not match:
        return None
    return match.group(1).upper()


def _extract_tool_map(tools: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    tool_map: dict[str, dict[str, Any]] = {}
    if not tools:
        return tool_map
    for entry in tools:
        if not isinstance(entry, dict):
            continue
        func = entry.get("function")
        if isinstance(func, dict) and isinstance(func.get("name"), str):
            tool_map[func["name"]] = func
        elif isinstance(entry.get("name"), str):
            tool_map[entry["name"]] = entry
    return tool_map


def _latest_user_text(messages: list[ChatMessage]) -> str:
    for msg in reversed(messages):
        if msg.role == "user":
            return extract_text_from_content(msg.content).strip()
    if messages:
        return extract_text_from_content(messages[-1].content).strip()
    return ""


def _is_json_mode(request: ChatCompletionRequest) -> bool:
    rf = request.response_format
    if not isinstance(rf, dict):
        return False
    return rf.get("type") in {"json_object", "json_schema"}


def _extract_candidate_rule_ids(messages: list[ChatMessage]) -> list[str]:
    seen: list[str] = []
    for msg in messages:
        text = extract_text_from_content(msg.content)
        for found in _JSON_ID_FIELD_RE.findall(text):
            if found not in seen:
                seen.append(found)
        for found in _RULE_ID_RE.findall(text):
            normalized = found.upper()
            if normalized not in seen:
                seen.append(normalized)
    return seen


def _build_json_object_reply(request: ChatCompletionRequest) -> str:
    combined_prompt = "\n".join(extract_text_from_content(m.content) for m in request.messages)
    user_text = _latest_user_text(request.messages)
    candidates = _extract_candidate_rule_ids(request.messages)
    selected_ids = candidates[:2] if candidates else ["RULE-001"]

    has_thermal = _contains_any(user_text, _THERMAL_KEYWORDS)
    has_handoff = _contains_any(user_text, _HANDOFF_KEYWORDS)
    order_id = _extract_order_id(user_text)

    if has_thermal:
        category = "thermal_safety"
        reason = "检测到发烫/鼓包/焦味等热安全风险，匹配安全停用与优先售后规则。"
    elif has_handoff:
        category = "human_handoff"
        reason = "用户明确请求转接人工客服，匹配人工升级规则。"
    elif order_id or _contains_any(user_text, _ORDER_KEYWORDS):
        category = "order_query"
        reason = "用户咨询订单或物流状态，匹配订单查询与履约规则。"
    elif _contains_any(user_text, _POLICY_KEYWORDS):
        category = "after_sales_policy"
        reason = "用户咨询退换货或质保政策，匹配售后政策规则。"
    else:
        category = "troubleshooting"
        reason = "匹配常见设备排查与客服应答规则。"

    rf = request.response_format or {}
    if rf.get("type") == "json_schema" and isinstance(rf.get("json_schema"), dict):
        schema = rf["json_schema"].get("schema")
        if isinstance(schema, dict) and isinstance(schema.get("properties"), dict):
            result: dict[str, Any] = {}
            for prop_name, prop_spec in schema["properties"].items():
                prop_type = prop_spec.get("type") if isinstance(prop_spec, dict) else None
                lowered = prop_name.lower()
                if prop_type == "array":
                    result[prop_name] = selected_ids
                elif prop_type == "boolean":
                    result[prop_name] = has_thermal or has_handoff
                elif prop_type in {"number", "integer"}:
                    result[prop_name] = 0.92 if prop_type == "number" else 1
                elif "reason" in lowered or "summary" in lowered:
                    result[prop_name] = reason
                elif "category" in lowered or "intent" in lowered:
                    result[prop_name] = category
                elif "order" in lowered:
                    result[prop_name] = order_id or ""
                else:
                    result[prop_name] = "ok"
            return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    payload: dict[str, Any] = {
        "selected_rule_ids": selected_ids,
        "reason": reason,
        "confidence": 0.92,
    }
    if '"rule_ids"' in combined_prompt or "rule_ids" in combined_prompt.replace(
        "selected_rule_ids", ""
    ):
        payload["rule_ids"] = selected_ids
    if "selected_ids" in combined_prompt:
        payload["selected_ids"] = selected_ids
    if "matched_rules" in combined_prompt:
        payload["matched_rules"] = selected_ids
    if "needs_human" in combined_prompt:
        payload["needs_human"] = has_thermal or has_handoff
    if "category" in combined_prompt:
        payload["category"] = category
    if "intent" in combined_prompt:
        payload["intent"] = category

    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _synthesize_tool_args(
    tool_name: str,
    tool_spec: dict[str, Any],
    *,
    user_text: str,
    order_id: str | None,
) -> dict[str, Any]:
    params = tool_spec.get("parameters") if isinstance(tool_spec, dict) else None
    properties = params.get("properties") if isinstance(params, dict) else None
    required = params.get("required") if isinstance(params, dict) else None
    props = properties if isinstance(properties, dict) else {}
    req_fields = [r for r in required if isinstance(r, str)] if isinstance(required, list) else []

    args: dict[str, Any] = {}
    has_thermal = _contains_any(user_text, _THERMAL_KEYWORDS)

    if tool_name == "query_order":
        target_order = order_id or "DEMO-1001"
        if not props or "order_id" in props:
            args["order_id"] = target_order
        elif "order_no" in props:
            args["order_no"] = target_order
        elif "id" in props:
            args["id"] = target_order
        elif req_fields:
            args[req_fields[0]] = target_order
        else:
            args["order_id"] = target_order
    elif tool_name == "handoff_to_human":
        reason_text = (
            "设备存在发烫/电池安全风险，申请优先转接人工客服"
            if has_thermal
            else "用户主动请求转接人工客服协助处理"
        )
        if not props or "reason" in props:
            args["reason"] = reason_text
        if "summary" in props:
            args["summary"] = user_text[:120] or reason_text
        if "issue_summary" in props:
            args["issue_summary"] = user_text[:120] or reason_text
        if "priority" in props:
            args["priority"] = "high" if has_thermal else "normal"
        if order_id and "order_id" in props:
            args["order_id"] = order_id
    else:
        for field in req_fields:
            spec = props.get(field, {})
            field_type = spec.get("type") if isinstance(spec, dict) else "string"
            if "order" in field.lower() and order_id:
                args[field] = order_id
            elif field_type == "integer":
                args[field] = 1
            elif field_type == "number":
                args[field] = 1.0
            elif field_type == "boolean":
                args[field] = True
            elif field_type == "array":
                args[field] = []
            elif field_type == "object":
                args[field] = {}
            else:
                args[field] = user_text[:120] or "ok"

    for field in req_fields:
        if field not in args:
            spec = props.get(field, {})
            field_type = spec.get("type") if isinstance(spec, dict) else "string"
            if field_type == "boolean":
                args[field] = False
            elif field_type == "integer":
                args[field] = 1
            elif field_type == "number":
                args[field] = 1.0
            elif field_type == "array":
                args[field] = []
            elif field_type == "object":
                args[field] = {}
            else:
                args[field] = user_text[:120] or "ok"

    return args


def _summarize_tool_messages(messages: list[ChatMessage]) -> str:
    trailing_tools: list[ChatMessage] = []
    for msg in reversed(messages):
        if msg.role == "tool":
            trailing_tools.append(msg)
        else:
            break
    trailing_tools.reverse()

    snippets: list[str] = []
    for msg in trailing_tools:
        raw = extract_text_from_content(msg.content).strip()
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            snippets.append(raw[:240])
        else:
            if isinstance(parsed, dict):
                parts = [
                    f"{k}: {v}"
                    for k, v in list(parsed.items())[:6]
                    if v is not None and v != ""
                ]
                snippets.append("，".join(parts) if parts else raw[:240])
            else:
                snippets.append(str(parsed)[:240])

    joined = "；".join(snippets) if snippets else "工具已返回查询结果"
    prior_user = _latest_user_text(messages)
    if _contains_any(prior_user, _THERMAL_KEYWORDS):
        return (
            "【安全提示】请先立即停止使用并断开设备电源，切勿继续充电。"
            f"同时为您同步最新处理结果：{joined}。如需进一步人工跟进请随时告知。"
        )
    return f"已为您查询并核实到最新信息：{joined}。如还有其他问题或需要人工客服协助，请随时告诉我。"


def _build_domain_text_reply(user_text: str) -> str:
    if _contains_any(user_text, _THERMAL_KEYWORDS):
        return (
            "【安全提示】检测到设备出现发烫、鼓包或焦味等电池/热安全隐患，请立即停止使用并断开电源，"
            "切勿继续充电或自行拆解，请将设备放置在通风干燥且远离易燃物的位置。"
            "请提供订单号或直接联系官方人工客服，我们将为您优先安排安全检测与换新处理。"
        )
    if _contains_any(user_text, _AUDIO_TROUBLESHOOT_KEYWORDS):
        return (
            "建议先按以下步骤快速排查：1）确认耳机电量充足并清洁充电触点；"
            "2）在手机蓝牙中忽略该设备后长按充电盒按键重置并重新配对；"
            "3）切换另一台设备测试以排除播放端设置问题。"
            "若仍无声音或断连，请提供订单号（如 DEMO-1001），我可为您进一步核查售后质保。"
        )
    if _contains_any(user_text, _POLICY_KEYWORDS):
        return (
            "关于售后服务政策：未拆封或保持商品完好支持 7 天无理由退货，"
            "质量问题支持 15 天换货及 1 年官方质保。"
            "如需查询具体订单的售后资格或申请换新，请提供您的订单号（如 DEMO-... 或 ORD-...）。"
        )
    order_id = _extract_order_id(user_text)
    if order_id:
        return (
            f"已收到您提供的订单号 {order_id}。当前为离线模拟模式，暂未接入实时物流接口，"
            "如需查询完整订单详情或办理退换货，可开启订单查询工具或联系人工客服协助处理。"
        )
    if _contains_any(user_text, _ORDER_KEYWORDS):
        return (
            "我可以帮您核查订单与物流进度，请提供您的完整订单号（例如 DEMO-1001 或 ORD-20250001），"
            "我会立即为您查询最新状态。"
        )
    if _contains_any(user_text, _HANDOFF_KEYWORDS):
        return (
            "好的，已记录您的人工客服协助需求。请简要补充您遇到的问题或订单号，"
            "人工专员接入后将第一时间为您处理。"
        )
    preview = user_text[:60] if user_text else "您的咨询"
    return (
        f"已收到关于「{preview}」的反馈。建议先核对设备状态与基础连接设置；"
        "若涉及具体订单查询、退换货或需要人工客服介入，请补充订单号或具体故障现象。"
    )


def _split_chunks(text: str, chunk_size: int = 8) -> list[str]:
    if not text:
        return [""]
    return [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)]


class MockEchoProvider:
    """Deterministic, domain-aware offline upstream LLM provider."""

    def __init__(self, config: ProviderConfig, *, seed: int = 42) -> None:
        self.config = config
        self._seed = seed
        self._rng = random.Random(seed)

    def __repr__(self) -> str:
        return f"MockEchoProvider(name={self.config.name!r}, seed={self._seed!r})"

    def _maybe_inject_fault(self) -> None:
        rl_rate = self.config.mock_rate_limit_rate
        fault_rate = self.config.mock_fault_rate
        if rl_rate <= 0.0 and fault_rate <= 0.0:
            return
        roll = self._rng.random()
        if roll < rl_rate:
            raise UpstreamError(
                status_code=429,
                error_code="upstream_rate_limited",
                detail=f"Mock rate limit injected by provider '{self.config.name}'",
                retryable=True,
                provider_name=self.config.name,
            )
        if roll < rl_rate + fault_rate:
            raise UpstreamError(
                status_code=502,
                error_code="upstream_bad_gateway",
                detail=f"Mock upstream fault injected by provider '{self.config.name}'",
                retryable=True,
                provider_name=self.config.name,
            )

    def _next_call_id(self) -> str:
        return f"call_{self._rng.getrandbits(48):012x}"

    def _next_completion_id(self) -> str:
        return f"chatcmpl-{self._rng.getrandbits(64):016x}"

    def _plan_reply(self, request: ChatCompletionRequest) -> _MockReplyPlan:
        if _is_json_mode(request):
            return _MockReplyPlan(
                content=_build_json_object_reply(request),
                tool_calls=None,
                finish_reason="stop",
            )

        latest_msg = request.messages[-1]
        if latest_msg.role == "tool":
            return _MockReplyPlan(
                content=_summarize_tool_messages(request.messages),
                tool_calls=None,
                finish_reason="stop",
            )

        user_text = _latest_user_text(request.messages)
        tool_map = _extract_tool_map(request.tools)

        if tool_map and latest_msg.role == "user" and request.tool_choice != "none":
            order_id = _extract_order_id(user_text)
            chosen_tool: str | None = None

            if isinstance(request.tool_choice, dict) and request.tool_choice.get("type") == (
                "function"
            ):
                fn = request.tool_choice.get("function")
                if isinstance(fn, dict) and isinstance(fn.get("name"), str):
                    if fn["name"] in tool_map:
                        chosen_tool = fn["name"]

            if chosen_tool is None:
                if _contains_any(user_text, _HANDOFF_KEYWORDS) and "handoff_to_human" in tool_map:
                    chosen_tool = "handoff_to_human"
                elif order_id is not None and "query_order" in tool_map:
                    chosen_tool = "query_order"

            if chosen_tool is not None:
                args = _synthesize_tool_args(
                    chosen_tool,
                    tool_map[chosen_tool],
                    user_text=user_text,
                    order_id=order_id,
                )
                tool_call = {
                    "id": self._next_call_id(),
                    "type": "function",
                    "function": {
                        "name": chosen_tool,
                        "arguments": json.dumps(args, ensure_ascii=False),
                    },
                }
                return _MockReplyPlan(
                    content=None,
                    tool_calls=[tool_call],
                    finish_reason="tool_calls",
                )

        return _MockReplyPlan(
            content=_build_domain_text_reply(user_text),
            tool_calls=None,
            finish_reason="stop",
        )

    def _compute_usage(
        self,
        request: ChatCompletionRequest,
        plan: _MockReplyPlan,
    ) -> tuple[int, int, int]:
        prompt_tokens = estimate_messages_tokens(request.messages, request.tools)
        if plan.tool_calls:
            completion_tokens = estimate_tokens(json.dumps(plan.tool_calls, ensure_ascii=False))
        else:
            completion_tokens = estimate_tokens(plan.content or "")
        return prompt_tokens, completion_tokens, prompt_tokens + completion_tokens

    async def complete(
        self,
        request: ChatCompletionRequest,
        request_id: str | None = None,
    ) -> ProviderCallResult:
        """Simulate an async non-streaming chat completion call."""
        _ = request_id
        started = time.perf_counter()
        self._maybe_inject_fault()

        base_ms = self.config.mock_latency_ms
        jitter_ms = self.config.mock_jitter_ms
        if base_ms > 0.0 or jitter_ms > 0.0:
            jitter = self._rng.uniform(-jitter_ms, jitter_ms) if jitter_ms > 0.0 else 0.0
            sleep_ms = max(0.0, base_ms + jitter)
            if sleep_ms > 0.0:
                await asyncio.sleep(sleep_ms / 1000.0)

        actual_model = self.config.resolve_model(request.model)
        plan = self._plan_reply(request)
        prompt_tokens, completion_tokens, total_tokens = self._compute_usage(request, plan)

        message: dict[str, Any] = {
            "role": "assistant",
            "content": plan.content,
        }
        if plan.tool_calls:
            message["tool_calls"] = plan.tool_calls

        response_payload: dict[str, Any] = {
            "id": self._next_completion_id(),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": actual_model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": plan.finish_reason,
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
            },
        }

        latency_ms = round((time.perf_counter() - started) * 1000.0, 3)
        cost_usd = estimate_cost_usd(self.config, prompt_tokens, completion_tokens)

        return ProviderCallResult(
            response=response_payload,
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
        """Simulate an async streaming chat completion yielding standard OpenAI SSE chunks."""
        _ = request_id
        self._maybe_inject_fault()

        if self.config.mock_ttft_ms > 0.0:
            await asyncio.sleep(self.config.mock_ttft_ms / 1000.0)

        actual_model = self.config.resolve_model(request.model)
        completion_id = self._next_completion_id()
        created = int(time.time())
        plan = self._plan_reply(request)
        prompt_tokens, completion_tokens, total_tokens = self._compute_usage(request, plan)

        token_delay_s = self.config.mock_token_delay_ms / 1000.0

        if plan.tool_calls:
            for idx, tc in enumerate(plan.tool_calls):
                header_delta: dict[str, Any] = {
                    "tool_calls": [
                        {
                            "index": idx,
                            "id": tc["id"],
                            "type": "function",
                            "function": {
                                "name": tc["function"]["name"],
                                "arguments": "",
                            },
                        }
                    ]
                }
                if idx == 0:
                    header_delta["role"] = "assistant"
                    header_delta["content"] = None

                header_chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": actual_model,
                    "choices": [{"index": 0, "delta": header_delta, "finish_reason": None}],
                }
                yield StreamChunkEvent(
                    sse_line=f"data: {json.dumps(header_chunk, ensure_ascii=False)}\n\n",
                    is_first_token=(idx == 0),
                )

                for piece in _split_chunks(tc["function"]["arguments"], chunk_size=16):
                    if token_delay_s > 0.0:
                        await asyncio.sleep(token_delay_s)
                    arg_chunk = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": actual_model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": idx,
                                            "function": {"arguments": piece},
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                    yield StreamChunkEvent(
                        sse_line=f"data: {json.dumps(arg_chunk, ensure_ascii=False)}\n\n",
                    )
        else:
            pieces = _split_chunks(plan.content or "", chunk_size=8)
            for idx, piece in enumerate(pieces):
                if idx > 0 and token_delay_s > 0.0:
                    await asyncio.sleep(token_delay_s)
                delta: dict[str, Any] = {"content": piece}
                if idx == 0:
                    delta["role"] = "assistant"
                chunk_obj = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": actual_model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                }
                yield StreamChunkEvent(
                    sse_line=f"data: {json.dumps(chunk_obj, ensure_ascii=False)}\n\n",
                    is_first_token=(idx == 0 and bool(piece)),
                    content_delta=piece,
                )

        finish_chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": actual_model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": plan.finish_reason}],
        }
        yield StreamChunkEvent(
            sse_line=f"data: {json.dumps(finish_chunk, ensure_ascii=False)}\n\n",
        )

        usage_chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": actual_model,
            "choices": [],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
            },
        }
        yield StreamChunkEvent(
            sse_line=f"data: {json.dumps(usage_chunk, ensure_ascii=False)}\n\n",
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
        )

        yield StreamChunkEvent(sse_line="data: [DONE]\n\n", is_done=True)

    async def aclose(self) -> None:
        """No-op resource cleanup for offline mock provider."""
        return None
