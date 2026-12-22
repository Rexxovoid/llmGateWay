"""Two-tier exact + lightweight bilingual semantic cache with LRU eviction and TTL."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import threading
import time
import unicodedata
from collections import Counter, OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from llmgateway.config import CacheConfig
from llmgateway.models import CacheStatsSnapshot, CacheStatus, ChatCompletionRequest, ChatMessage

SAFETY_TERMS: frozenset[str] = frozenset(
    {"发烫", "烫手", "鼓包", "焦味", "冒烟", "起火", "漏液", "进水"}
)

_CN_FILLER_PHRASES: tuple[str, ...] = (
    "请问一下",
    "麻烦问一下",
    "麻烦问下",
    "想问一下",
    "想问下",
    "问一下",
    "问下",
    "帮我看看",
    "帮我看下",
    "帮我查一下",
    "帮我查下",
    "请问",
    "您好",
    "你好",
    "怎么办啊",
    "怎么办呢",
    "怎么办",
    "该怎么办",
    "要怎么办",
    "咋办啊",
    "咋办呢",
    "咋办",
    "咋整",
    "咋搞",
    "怎么搞",
    "怎么弄",
    "如何处理",
    "怎么处理",
    "如何解决",
    "怎么解决",
    "怎么回事",
    "什么情况",
    "我这个",
    "我这儿",
    "我这里",
    "我这",
    "我那个",
    "我那",
    "我的",
    "一下子",
    "突然间",
    "突然",
    "忽然",
    "刚才",
    "刚刚",
    "好像",
    "感觉",
    "有点",
    "一下",
)
_CN_FILLER_RE = re.compile("|".join(sorted(_CN_FILLER_PHRASES, key=len, reverse=True)))
_CN_PARTICLES_RE = re.compile(r"[了呢啊呀吧嘛哦喔哈啦咯的得地吗]")
_EN_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "the",
        "please",
        "hi",
        "hello",
        "hey",
        "just",
        "suddenly",
        "really",
        "very",
        "my",
        "i",
        "me",
        "do",
        "is",
        "are",
        "am",
        "to",
    }
)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_NO_SYSTEM_SENTINEL = "<no-system-prompt>"


class CacheLookupResult(BaseModel):
    """Result of a two-tier cache lookup."""

    status: CacheStatus
    response: dict[str, Any] | None = None
    similarity: float | None = None
    cache_key: str | None = None
    source_provider: str | None = None
    source_model: str | None = None


@dataclass
class _ExactEntry:
    cache_key: str
    response: dict[str, Any]
    provider: str
    actual_model: str
    expires_at: float


@dataclass
class _SemanticEntry:
    cache_key: str
    scope_key: tuple[str, str]
    vector: dict[str, float]
    safety_terms: frozenset[str]
    response: dict[str, Any]
    provider: str
    actual_model: str
    expires_at: float


def _normalize_content(content: Any) -> Any:
    """Canonically normalize message content for exact-key hashing."""
    if content is None:
        return None
    if isinstance(content, str):
        return content.replace("\r\n", "\n").replace("\r", "\n").strip()
    if isinstance(content, list):
        normalized_items: list[Any] = []
        for item in content:
            if isinstance(item, str):
                normalized_items.append(item.replace("\r\n", "\n").replace("\r", "\n").strip())
            elif isinstance(item, dict):
                item_copy = dict(item)
                if isinstance(item_copy.get("text"), str):
                    item_copy["text"] = (
                        item_copy["text"].replace("\r\n", "\n").replace("\r", "\n").strip()
                    )
                normalized_items.append(item_copy)
            else:
                normalized_items.append(item)
        return normalized_items
    return content


def _normalize_message(msg: ChatMessage) -> dict[str, Any]:
    """Produce a canonical dictionary representation of a chat message."""
    normalized: dict[str, Any] = {
        "role": msg.role.strip().lower(),
        "content": _normalize_content(msg.content),
    }
    if msg.name is not None:
        normalized["name"] = msg.name
    if msg.tool_call_id is not None:
        normalized["tool_call_id"] = msg.tool_call_id
    if msg.tool_calls is not None:
        normalized["tool_calls"] = msg.tool_calls
    if msg.model_extra:
        extras = {k: v for k, v in msg.model_extra.items() if v is not None}
        if extras:
            normalized["extra"] = extras
    return normalized


def compute_exact_cache_key(request: ChatCompletionRequest) -> str:
    """Compute a deterministic SHA-256 cache key for a chat completion request.

    Hashes model, normalized messages, tools, tool_choice, response_format,
    max_tokens, and any non-None extra fields (such as thinking/reasoning params).
    """
    extra_fields: dict[str, Any] = {}
    if request.model_extra:
        extra_fields = {k: v for k, v in request.model_extra.items() if v is not None}

    canonical_payload: dict[str, Any] = {
        "model": request.model.strip(),
        "messages": [_normalize_message(m) for m in request.messages],
        "tools": request.tools or None,
        "tool_choice": request.tool_choice,
        "response_format": request.response_format,
        "max_tokens": request.max_tokens,
        "extra": extra_fields,
    }
    encoded = json.dumps(
        canonical_payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _extract_message_text(content: Any) -> tuple[str, bool]:
    """Extract plain text from message content and report whether non-text media is present."""
    if content is None:
        return "", False
    if isinstance(content, str):
        return content, False
    if isinstance(content, list):
        parts: list[str] = []
        has_media = False
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                item_type = item.get("type")
                if item_type == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                else:
                    has_media = True
            else:
                has_media = True
        return "\n".join(parts), has_media
    return str(content), False


def _compute_system_prompt_hash(messages: list[ChatMessage]) -> str:
    """Hash all system/developer messages to strictly scope semantic cache entries."""
    system_parts: list[dict[str, Any]] = [
        _normalize_message(m)
        for m in messages
        if m.role.strip().lower() in {"system", "developer"}
    ]
    if not system_parts:
        raw = _NO_SYSTEM_SENTINEL
    else:
        raw = json.dumps(
            system_parts,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _extract_semantic_query(messages: list[ChatMessage]) -> str | None:
    """Extract semantic query text from non-system messages.

    Returns ``None`` if messages involve tool execution or non-text media, which
    should not participate in semantic matching.
    """
    segments: list[str] = []
    for msg in messages:
        role = msg.role.strip().lower()
        if role in {"system", "developer"}:
            continue
        if role == "tool" or msg.tool_calls:
            return None
        text, has_media = _extract_message_text(msg.content)
        if has_media:
            return None
        stripped = text.strip()
        if stripped:
            segments.append(stripped)
    if not segments:
        return None
    return "\n".join(segments)


def extract_safety_terms(text: str) -> frozenset[str]:
    """Return the set of physical/electrical safety terms present in ``text``."""
    return frozenset(term for term in SAFETY_TERMS if term in text)


def _normalize_semantic_core(text: str) -> str:
    """Normalize bilingual text by canonicalizing colloquial phrasing and filler particles."""
    lowered = unicodedata.normalize("NFKC", text).lower()
    canonical = (
        lowered.replace("没有", "没")
        .replace("无声", "没声音")
        .replace("无法", "不能")
        .replace("充不了", "不能充")
        .replace("充不进", "不能充")
        .replace("连不上", "不能连")
    )
    cleaned = _CN_FILLER_RE.sub("", canonical)
    cleaned = _CN_PARTICLES_RE.sub("", cleaned)

    cjk_len = sum(len(m.group(0)) for m in _CJK_RUN_RE.finditer(cleaned))
    ascii_words = [w for w in _ASCII_TOKEN_RE.findall(cleaned) if w not in _EN_STOPWORDS]
    if cjk_len < 2 and not ascii_words:
        return canonical
    return cleaned


def _extract_weighted_tf(
    text: str,
    prefix: str,
    weight: float,
    *,
    filter_en_stopwords: bool,
) -> dict[str, float]:
    """Build an L2-normalized sparse TF vector of CJK character bigrams and ASCII words."""
    counts: Counter[str] = Counter()
    for match in _CJK_RUN_RE.finditer(text):
        run = match.group(0)
        if len(run) == 1:
            counts[f"{prefix}c1:{run}"] += 1
        else:
            for idx in range(len(run) - 1):
                counts[f"{prefix}c2:{run[idx : idx + 2]}"] += 1

    ascii_words = _ASCII_TOKEN_RE.findall(text)
    if filter_en_stopwords:
        filtered = [w for w in ascii_words if w not in _EN_STOPWORDS]
        ascii_words = filtered or ascii_words
    for word in ascii_words:
        counts[f"{prefix}w:{word}"] += 1

    if not counts:
        return {}
    norm = math.sqrt(sum(c * c for c in counts.values()))
    if norm == 0.0:
        return {}
    return {token: (count / norm) * weight for token, count in counts.items()}


def vectorize_text(text: str) -> dict[str, float]:
    """Compute a unit-norm bilingual CJK-bigram + ASCII-word TF vector."""
    raw = unicodedata.normalize("NFKC", text).lower()
    core = _normalize_semantic_core(text)

    combined = _extract_weighted_tf(core, "n:", 1.0, filter_en_stopwords=True)
    surface = _extract_weighted_tf(raw, "s:", 0.30, filter_en_stopwords=False)
    combined.update(surface)
    if not combined:
        return {}

    norm = math.sqrt(sum(v * v for v in combined.values()))
    if norm == 0.0:
        return {}
    return {token: val / norm for token, val in combined.items()}


def cosine_similarity(vec_a: dict[str, float], vec_b: dict[str, float]) -> float:
    """Compute cosine similarity between two L2-normalized sparse vectors."""
    if not vec_a or not vec_b:
        return 0.0
    if len(vec_a) > len(vec_b):
        vec_a, vec_b = vec_b, vec_a
    score = sum(val * vec_b.get(key, 0.0) for key, val in vec_a.items())
    return min(1.0, max(0.0, score))


class TwoTierCache:
    """Thread-safe two-tier exact + lightweight bilingual semantic response cache.

    Tier 1 performs canonical SHA-256 exact lookup. Tier 2 performs scoped
    bilingual character-bigram + ASCII-word TF cosine similarity lookup with a
    physical/electrical safety-term guard. Both tiers enforce TTL expiration and
    LRU eviction bounded by ``config.max_entries``.
    """

    def __init__(
        self,
        config: CacheConfig,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._config = config
        self._clock: Callable[[], float] = clock or time.monotonic
        self._lock = threading.Lock()
        self._exact_store: OrderedDict[str, _ExactEntry] = OrderedDict()
        self._semantic_store: OrderedDict[str, _SemanticEntry] = OrderedDict()
        self._exact_hits = 0
        self._semantic_hits = 0
        self._misses = 0
        self._bypasses = 0
        self._evictions = 0

    @property
    def config(self) -> CacheConfig:
        """Return the cache configuration."""
        return self._config

    def _should_bypass(self, request: ChatCompletionRequest, *, bypass: bool) -> bool:
        if not self._config.enabled or bypass:
            return True
        if (request.temperature or 0.0) > self._config.max_temperature_for_cache:
            return True
        return bool(request.stream and not self._config.cache_streaming)

    def _is_semantic_eligible(self, request: ChatCompletionRequest) -> bool:
        return bool(
            self._config.semantic_enabled
            and not request.tools
            and not request.response_format
        )

    def _prune_expired_locked(self, now: float) -> None:
        expired_exact = [k for k, entry in self._exact_store.items() if entry.expires_at <= now]
        for key in expired_exact:
            del self._exact_store[key]

        expired_semantic = [
            k for k, entry in self._semantic_store.items() if entry.expires_at <= now
        ]
        for key in expired_semantic:
            del self._semantic_store[key]

    def lookup(
        self,
        request: ChatCompletionRequest,
        *,
        bypass: bool = False,
    ) -> CacheLookupResult:
        """Look up a chat completion request across Tier 1 exact and Tier 2 semantic caches."""
        if self._should_bypass(request, bypass=bypass):
            with self._lock:
                self._bypasses += 1
            return CacheLookupResult(status="bypass")

        exact_key = compute_exact_cache_key(request)
        semantic_eligible = self._is_semantic_eligible(request)
        scope_key: tuple[str, str] | None = None
        query_vector: dict[str, float] | None = None
        query_safety_terms: frozenset[str] = frozenset()

        with self._lock:
            now = self._clock()
            exact_entry = self._exact_store.get(exact_key)
            if exact_entry is not None:
                if exact_entry.expires_at <= now:
                    del self._exact_store[exact_key]
                else:
                    self._exact_store.move_to_end(exact_key)
                    if exact_key in self._semantic_store:
                        self._semantic_store.move_to_end(exact_key)
                    self._exact_hits += 1
                    return CacheLookupResult(
                        status="exact_hit",
                        response=copy.deepcopy(exact_entry.response),
                        similarity=1.0,
                        cache_key=exact_key,
                        source_provider=exact_entry.provider,
                        source_model=exact_entry.actual_model,
                    )

            if semantic_eligible and self._semantic_store:
                query_text = _extract_semantic_query(request.messages)
                if query_text is not None:
                    query_vector = vectorize_text(query_text)
                    if query_vector:
                        scope_key = (
                            request.model.strip(),
                            _compute_system_prompt_hash(request.messages),
                        )
                        query_safety_terms = extract_safety_terms(query_text)

                        best_entry: _SemanticEntry | None = None
                        best_similarity = -1.0
                        expired_keys: list[str] = []

                        for key, sem_entry in self._semantic_store.items():
                            if sem_entry.expires_at <= now:
                                expired_keys.append(key)
                                continue
                            if sem_entry.scope_key != scope_key:
                                continue
                            if sem_entry.safety_terms != query_safety_terms:
                                continue
                            sim = cosine_similarity(query_vector, sem_entry.vector)
                            if sim >= self._config.semantic_threshold and sim >= best_similarity:
                                best_similarity = sim
                                best_entry = sem_entry

                        for key in expired_keys:
                            self._semantic_store.pop(key, None)

                        if best_entry is not None:
                            self._semantic_store.move_to_end(best_entry.cache_key)
                            if best_entry.cache_key in self._exact_store:
                                self._exact_store.move_to_end(best_entry.cache_key)
                            self._semantic_hits += 1
                            return CacheLookupResult(
                                status="semantic_hit",
                                response=copy.deepcopy(best_entry.response),
                                similarity=round(best_similarity, 6),
                                cache_key=best_entry.cache_key,
                                source_provider=best_entry.provider,
                                source_model=best_entry.actual_model,
                            )

            self._misses += 1
            return CacheLookupResult(status="miss", cache_key=exact_key)

    def store(
        self,
        request: ChatCompletionRequest,
        response_payload: dict[str, Any],
        *,
        provider: str,
        actual_model: str,
    ) -> None:
        """Store a response payload into Tier 1 exact cache and (when eligible) Tier 2 semantic."""
        if self._should_bypass(request, bypass=False):
            return

        exact_key = compute_exact_cache_key(request)
        payload_copy = copy.deepcopy(response_payload)

        semantic_data: tuple[tuple[str, str], dict[str, float], frozenset[str]] | None = None
        if self._is_semantic_eligible(request):
            query_text = _extract_semantic_query(request.messages)
            if query_text is not None:
                vec = vectorize_text(query_text)
                if vec:
                    scope_key = (
                        request.model.strip(),
                        _compute_system_prompt_hash(request.messages),
                    )
                    semantic_data = (scope_key, vec, extract_safety_terms(query_text))

        with self._lock:
            now = self._clock()
            self._prune_expired_locked(now)

            self._exact_store[exact_key] = _ExactEntry(
                cache_key=exact_key,
                response=payload_copy,
                provider=provider,
                actual_model=actual_model,
                expires_at=now + self._config.exact_ttl_seconds,
            )
            self._exact_store.move_to_end(exact_key)

            while len(self._exact_store) > self._config.max_entries:
                evicted_key, _ = self._exact_store.popitem(last=False)
                self._semantic_store.pop(evicted_key, None)
                self._evictions += 1

            if semantic_data is not None:
                scope_key, vec, safety_terms = semantic_data
                self._semantic_store[exact_key] = _SemanticEntry(
                    cache_key=exact_key,
                    scope_key=scope_key,
                    vector=vec,
                    safety_terms=safety_terms,
                    response=copy.deepcopy(payload_copy),
                    provider=provider,
                    actual_model=actual_model,
                    expires_at=now + self._config.semantic_ttl_seconds,
                )
                self._semantic_store.move_to_end(exact_key)

                while len(self._semantic_store) > self._config.max_entries:
                    self._semantic_store.popitem(last=False)
                    self._evictions += 1

    def clear(self) -> int:
        """Clear both cache tiers and return the count of unique entries removed."""
        with self._lock:
            removed = len(set(self._exact_store.keys()) | set(self._semantic_store.keys()))
            self._exact_store.clear()
            self._semantic_store.clear()
            return removed

    def stats(self) -> CacheStatsSnapshot:
        """Return a live telemetry snapshot of cache occupancy, hits, misses, and evictions."""
        with self._lock:
            now = self._clock()
            self._prune_expired_locked(now)
            total_hits = self._exact_hits + self._semantic_hits
            total_lookups = total_hits + self._misses
            hit_rate = (total_hits / total_lookups) if total_lookups > 0 else 0.0
            return CacheStatsSnapshot(
                enabled=self._config.enabled,
                exact_entries=len(self._exact_store),
                semantic_entries=len(self._semantic_store),
                exact_hits=self._exact_hits,
                semantic_hits=self._semantic_hits,
                misses=self._misses,
                bypasses=self._bypasses,
                evictions=self._evictions,
                hit_rate=round(hit_rate, 6),
            )
