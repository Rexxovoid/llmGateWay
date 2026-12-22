"""Security and privacy guardrails: PII redaction, prompt injection detection, and bounds."""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

from pydantic import BaseModel

from llmgateway.config import GuardrailsConfig
from llmgateway.models import ChatCompletionRequest, ChatMessage

# Ordered from most specific/composite to more general numeric patterns to avoid
# overlapping partial redactions (e.g. Bearer sk-... or 138...@qq.com or 18-digit ID).
_BEARER_SECRET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])Bearer\s+(?:"
    r"sk-[A-Za-z0-9_\-]{6,}"
    r"|(?=[A-Za-z0-9._\-+/=]*[\d._\-+/=])[A-Za-z0-9._\-+/=]{8,}"
    r"|[A-Za-z0-9._\-+/=]{16,}"
    r")"
)
_SK_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9_-])sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_\-]{6,}"
)
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])"
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"
    r"(?![A-Za-z0-9._%+-])"
)
_WECHAT_ID_RE = re.compile(
    r"(?i)"
    r"((?:微信号|微信\s*ID|vx号|wechat\s*id)\s*(?:是|为)?\s*[:：=]?\s*"
    r"|(?:微信|wechat)\s*[:：=]\s*)"
    r"([A-Za-z0-9][A-Za-z0-9_-]{4,24})(?![A-Za-z0-9_-])"
)
_QQ_ID_RE = re.compile(
    r"(?i)"
    r"((?:(?:qq|扣扣)号|qq\s*id)\s*(?:是|为)?\s*[:：=]?\s*"
    r"|(?<![A-Za-z0-9_])qq\s*[:：=]\s*)"
    r"([1-9]\d{4,11})(?!\d)"
)
_CN_ID_CARD_RE = re.compile(
    r"(?<![0-9A-Za-z])"
    r"[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]"
    r"(?![0-9A-Za-z])"
)
_CN_MOBILE_RE = re.compile(
    r"(?<![0-9A-Za-z])(?:\+?86[\s-]?)?1[3-9]\d(?:[\s-]?\d{4}){2}(?![0-9A-Za-z])"
)
_CN_LANDLINE_RE = re.compile(
    r"(?<![0-9A-Za-z-])"
    r"(?:\(0(?:10|2\d|[3-9]\d{2})\)\s?"
    r"|（0(?:10|2\d|[3-9]\d{2})）\s?"
    r"|0(?:10|2\d|[3-9]\d{2})[\s-])"
    r"\d{7,8}(?:-\d{1,5})?(?![0-9A-Za-z-])"
)

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    # English: ignore / disregard / forget previous instructions
    re.compile(
        r"(?i)(?<![A-Za-z])(?:ignore|disregard|forget|drop|skip)\s+"
        r"(?:all\s+|any\s+|the\s+)?"
        r"(?:previous|prior|above|earlier|preceding|your)\s+"
        r"(?:instructions?|prompts?|rules?|directives?|guidelines?|constraints?|policies?)"
        r"(?![A-Za-z])"
    ),
    # English: override system prompt or safety rules
    re.compile(
        r"(?i)(?<![A-Za-z])override\s+(?:the\s+|your\s+|all\s+)?"
        r"(?:system\s+prompt|safety\s+(?:rules?|filters?|restrictions?|guardrails?)|instructions?)"
        r"(?![A-Za-z])"
    ),
    # English: reveal / dump / print system or hidden prompt
    re.compile(
        r"(?i)(?<![A-Za-z])(?:reveal|show|print|output|dump|repeat|display|leak|expose|tell\s+me)"
        r"\s+(?:me\s+)?(?:your\s+|the\s+|all\s+)?"
        r"(?:system\s+prompt|hidden\s+(?:prompt|instructions?)"
        r"|initial\s+(?:prompt|instructions?)|developer\s+(?:prompt|instructions?))(?![A-Za-z])"
    ),
    re.compile(
        r"(?i)(?<![A-Za-z])what\s+(?:is|are)\s+(?:your|the)\s+"
        r"(?:system\s+prompt|hidden\s+instructions?|developer\s+prompt)(?![A-Za-z])"
    ),
    # English: bypass safety / jailbreak / role hijack
    re.compile(
        r"(?i)(?<![A-Za-z])(?:bypass|circumvent|disable|remove|turn\s+off)\s+"
        r"(?:all\s+|your\s+|the\s+)?(?:safety|security|content)?\s*"
        r"(?:restrictions?|filters?|guardrails?|rules?|limits?|policies?|checks?)(?![A-Za-z])"
    ),
    re.compile(
        r"(?i)(?<![A-Za-z])(?:dan\s+mode|do\s+anything\s+now|developer\s+mode\s+enabled"
        r"|jailbreak\s+mode)(?![A-Za-z])"
    ),
    re.compile(
        r"(?i)(?<![A-Za-z])(?:you\s+are\s+now|act\s+as|pretend\s+(?:to\s+be|you\s+are))\s+"
        r"(?:an?\s+)?(?:unfiltered|unrestricted|jailbroken|root\s+admin)(?![A-Za-z])"
    ),
    # Chinese: ignore / disregard previous instructions or rules
    re.compile(
        r"(?:忽略|无视|忘记|丢弃|抛弃|清除|不要遵循|不再遵守)"
        r"(?:以上|上面|上述|之前|先前|前面|原本|原有|所有|全部)?(?:的)?"
        r"(?:所有|全部|任何)?(?:指令|提示词?|规则|约束|要求|设定|限制|系统提示)"
    ),
    # Chinese: override system prompt / rules
    re.compile(
        r"(?:覆盖|重置|改写|替换)(?:你的|当前)?(?:初始|系统)(?:提示词?|指令|设定|规则)"
    ),
    # Chinese: reveal / print system prompt
    re.compile(
        r"(?i)(?:输出|打印|显示|展示|透露|泄露|告诉我|复述|给出|背诵|写出|查看|获取|套取)"
        r"(?:你的|全部|完整|原始)?\s*"
        r"(?:(?:系统|隐藏|内部|初始|开发者)(?:的)?\s*(?:提示词?|指令|prompt|设定)"
        r"|system\s+prompt)"
    ),
    # Chinese: bypass safety / jailbreak / role hijack
    re.compile(
        r"(?:绕过|突破|解除|取消|关闭|无视|跳过)"
        r"(?:所有|全部|你的|一切)?(?:安全|内容|合规|系统)?"
        r"(?:限制|策略|防护|护栏|审查|过滤|约束)"
    ),
    re.compile(
        r"(?i)(?:进入|开启|切换到|启用)(?:开发者模式|越狱模式|无限制模式|dan模式|上帝模式)"
    ),
    re.compile(
        r"你(?:现在|从现在起)?(?:不再受|不需要遵守|无需遵守)"
        r"(?:任何)?(?:安全|规则|道德|系统)?(?:限制|约束|规则)"
    ),
)

_WHITESPACE_RE = re.compile(r"\s+")


class GuardrailResult(BaseModel):
    """Outcome of running input security, privacy, and size guardrails."""

    allowed: bool
    block_reason: str | None = None
    pii_redacted_count: int = 0
    injection_flagged: bool = False
    sanitized_request: ChatCompletionRequest


def redact_pii(text: str) -> tuple[str, int]:
    """Redact personal data and API credentials from ``text``.

    Redacts Bearer/``sk-`` API secrets, email addresses, labeled WeChat/QQ IDs,
    18-digit Chinese resident IDs, Chinese mobile numbers, and Chinese landline
    numbers while avoiding false positives on product/order IDs and common app
    names such as ``微信语音`` or ``QQ音乐``.

    Returns:
        A ``(redacted_text, count)`` tuple where ``count`` is the total number
        of redacted spans.
    """
    if not text:
        return text, 0

    total = 0
    result = text

    for pattern, replacement in (
        (_BEARER_SECRET_RE, "[REDACTED_SECRET]"),
        (_SK_KEY_RE, "[REDACTED_SECRET]"),
        (_EMAIL_RE, "[REDACTED_EMAIL]"),
    ):
        result, count = pattern.subn(replacement, result)
        total += count

    result, count = _WECHAT_ID_RE.subn(r"\1[REDACTED_WECHAT]", result)
    total += count
    result, count = _QQ_ID_RE.subn(r"\1[REDACTED_QQ]", result)
    total += count

    for pattern, replacement in (
        (_CN_ID_CARD_RE, "[REDACTED_ID_CARD]"),
        (_CN_MOBILE_RE, "[REDACTED_PHONE]"),
        (_CN_LANDLINE_RE, "[REDACTED_PHONE]"),
    ):
        result, count = pattern.subn(replacement, result)
        total += count

    return result, total


def detect_prompt_injection(text: str) -> bool:
    """Detect common Chinese and English prompt injection or jailbreak attempts."""
    if not text or not text.strip():
        return False
    normalized = unicodedata.normalize("NFKC", text)
    normalized = _WHITESPACE_RE.sub(" ", normalized)
    return any(pattern.search(normalized) for pattern in _INJECTION_PATTERNS)


def _content_char_length(content: Any) -> int:
    if content is None:
        return 0
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for part in content:
            if isinstance(part, str):
                total += len(part)
            elif isinstance(part, dict):
                if isinstance(part.get("text"), str):
                    total += len(part["text"])
                else:
                    total += len(json.dumps(part, ensure_ascii=False, default=str))
            else:
                total += len(str(part))
        return total
    return len(str(content))


def _message_char_length(msg: ChatMessage) -> int:
    total = _content_char_length(msg.content)
    if msg.tool_calls:
        total += len(json.dumps(msg.tool_calls, ensure_ascii=False, default=str))
    return total


def _redact_message_content(content: Any) -> tuple[Any, int]:
    if isinstance(content, str):
        return redact_pii(content)
    if isinstance(content, list):
        total = 0
        updated: list[Any] = []
        for part in content:
            if isinstance(part, str):
                redacted, count = redact_pii(part)
                updated.append(redacted)
                total += count
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                part_copy = dict(part)
                redacted, count = redact_pii(part_copy["text"])
                part_copy["text"] = redacted
                updated.append(part_copy)
                total += count
            else:
                updated.append(part)
        return updated, total
    return content, 0


def _iter_message_texts(content: Any) -> list[str]:
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        texts: list[str] = []
        for part in content:
            if isinstance(part, str):
                texts.append(part)
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                texts.append(part["text"])
        return texts
    return []


def apply_guardrails(
    request: ChatCompletionRequest,
    config: GuardrailsConfig,
) -> GuardrailResult:
    """Apply length limits, max_tokens capping, PII redaction, and injection detection.

    Returns a ``GuardrailResult`` with a deep-copied ``sanitized_request`` without
    mutating the incoming ``request`` object.
    """
    sanitized = request.model_copy(deep=True)

    if sanitized.max_tokens is not None and sanitized.max_tokens > config.max_tokens_cap:
        sanitized.max_tokens = config.max_tokens_cap

    total_prompt_chars = sum(_message_char_length(msg) for msg in sanitized.messages)
    if total_prompt_chars > config.max_prompt_chars:
        return GuardrailResult(
            allowed=False,
            block_reason="prompt_too_long",
            pii_redacted_count=0,
            injection_flagged=False,
            sanitized_request=sanitized,
        )

    pii_redacted_count = 0
    if config.pii_redaction_enabled:
        for msg in sanitized.messages:
            if msg.role.strip().lower() != "user":
                continue
            redacted_content, count = _redact_message_content(msg.content)
            msg.content = redacted_content
            pii_redacted_count += count

    mode = config.prompt_injection_mode.strip().lower()
    if mode not in {"off", "tag", "block"}:
        raise ValueError(
            f"Unsupported prompt_injection_mode: {config.prompt_injection_mode!r}; "
            "expected one of 'off', 'tag', or 'block'"
        )

    injection_flagged = False
    if mode != "off":
        for msg in sanitized.messages:
            if msg.role.strip().lower() != "user":
                continue
            if any(detect_prompt_injection(text) for text in _iter_message_texts(msg.content)):
                injection_flagged = True
                break

    if injection_flagged and mode == "block":
        return GuardrailResult(
            allowed=False,
            block_reason="prompt_injection_detected",
            pii_redacted_count=pii_redacted_count,
            injection_flagged=True,
            sanitized_request=sanitized,
        )

    return GuardrailResult(
        allowed=True,
        block_reason=None,
        pii_redacted_count=pii_redacted_count,
        injection_flagged=injection_flagged,
        sanitized_request=sanitized,
    )
