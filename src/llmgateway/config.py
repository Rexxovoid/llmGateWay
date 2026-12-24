"""Declarative YAML/JSON configuration schema for llmGateWay."""

from __future__ import annotations

import os
import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from llmgateway.models import ProviderKind, RoutingStrategy

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_DOUBLE_QUOTE_ESCAPES: dict[str, str] = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    '"': '"',
    "\\": "\\",
}


class ServerConfig(BaseModel):
    """HTTP server binding and global concurrency protection."""

    model_config = ConfigDict(extra="forbid")

    host: str = "127.0.0.1"
    port: int = Field(default=9000, ge=1, le=65535)
    request_timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    max_concurrent_requests: int = Field(default=200, ge=1, le=5000)


class VirtualKeyConfig(BaseModel):
    """Tenant virtual API key with independent RPM/TPM rate limits and budget."""

    model_config = ConfigDict(extra="forbid")

    key_id: str = Field(min_length=1, max_length=64)
    api_key: str | None = None
    api_key_env: str | None = None
    tenant: str = Field(default="default", min_length=1, max_length=64)
    rpm_limit: int = Field(default=600, ge=1, le=1000000)
    tpm_limit: int = Field(default=200000, ge=100, le=100000000)
    daily_budget_usd: float = Field(default=50.0, gt=0, le=1000000)
    allowed_models: list[str] = Field(default_factory=list)
    is_admin: bool = False

    def resolve_secret(self) -> str | None:
        if self.api_key and self.api_key.strip():
            return self.api_key.strip()
        if self.api_key_env:
            val = os.environ.get(self.api_key_env, "").strip()
            if val:
                return val
        return None


class AuthConfig(BaseModel):
    """Gateway API authentication and rate-limit configuration."""

    model_config = ConfigDict(extra="forbid")

    require_api_key: bool = False
    admin_api_key: str | None = None
    admin_api_key_env: str = "LLMGATEWAY_ADMIN_KEY"
    default_rpm_limit: int = Field(default=600, ge=1, le=1000000)
    default_tpm_limit: int = Field(default=200000, ge=100, le=100000000)
    default_daily_budget_usd: float = Field(default=100.0, gt=0, le=1000000)
    keys: list[VirtualKeyConfig] = Field(default_factory=list)


class ProviderConfig(BaseModel):
    """Single upstream LLM provider backend definition."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    kind: ProviderKind = "mock_echo"
    enabled: bool = True
    base_url: str = "https://api.deepseek.com"
    chat_path: str = "/v1/chat/completions"
    api_key: str | None = None
    api_key_env: str | None = None
    default_model: str = "deepseek-chat"
    model_map: dict[str, str] = Field(default_factory=dict)
    priority: int = Field(default=1, ge=1, le=100)
    weight: int = Field(default=100, ge=1, le=10000)
    timeout_seconds: float = Field(default=45.0, gt=0, le=600)
    verify_tls: bool = True
    input_cost_per_1m_usd: float = Field(default=0.27, ge=0.0)
    output_cost_per_1m_usd: float = Field(default=1.10, ge=0.0)
    extra_headers: dict[str, str] = Field(default_factory=dict)
    # Mock provider simulation parameters (used when kind == "mock_echo")
    mock_latency_ms: float = Field(default=25.0, ge=0.0, le=60000)
    mock_jitter_ms: float = Field(default=10.0, ge=0.0, le=60000)
    mock_ttft_ms: float = Field(default=15.0, ge=0.0, le=60000)
    mock_token_delay_ms: float = Field(default=4.0, ge=0.0, le=5000)
    mock_fault_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    mock_rate_limit_rate: float = Field(default=0.0, ge=0.0, le=1.0)

    def resolve_api_key(self) -> str | None:
        if self.api_key and self.api_key.strip():
            return self.api_key.strip()
        if self.api_key_env:
            val = os.environ.get(self.api_key_env, "").strip()
            if val:
                return val
        return None

    def resolve_model(self, requested_model: str) -> str:
        return self.model_map.get(requested_model, self.default_model)


class RoutingConfig(BaseModel):
    """Multi-provider routing, model alias chains, and retry/failover policy."""

    model_config = ConfigDict(extra="forbid")

    strategy: RoutingStrategy = "priority_failover"
    model_routes: dict[str, list[str]] = Field(default_factory=dict)
    max_attempts: int = Field(default=3, ge=1, le=10)
    retry_on_statuses: list[int] = Field(default_factory=lambda: [429, 500, 502, 503, 504])
    ewma_alpha: float = Field(default=0.3, gt=0.0, le=1.0)


class CircuitBreakerConfig(BaseModel):
    """Per-provider three-state circuit breaker thresholds."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    failure_threshold: int = Field(default=3, ge=1, le=100)
    recovery_timeout_seconds: float = Field(default=15.0, gt=0.0, le=3600)
    half_open_max_calls: int = Field(default=2, ge=1, le=50)
    slow_call_threshold_ms: float | None = Field(default=None, gt=0.0)


class CacheConfig(BaseModel):
    """Two-tier exact + lightweight semantic response cache."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    exact_ttl_seconds: float = Field(default=300.0, gt=0.0, le=86400)
    max_entries: int = Field(default=1024, ge=1, le=100000)
    max_temperature_for_cache: float = Field(default=0.3, ge=0.0, le=2.0)
    semantic_enabled: bool = True
    semantic_threshold: float = Field(default=0.78, gt=0.0, le=1.0)
    semantic_ttl_seconds: float = Field(default=180.0, gt=0.0, le=86400)
    cache_streaming: bool = True


class GuardrailsConfig(BaseModel):
    """PII redaction, prompt injection protection, and request bounds."""

    model_config = ConfigDict(extra="forbid")

    pii_redaction_enabled: bool = True
    prompt_injection_mode: str = Field(default="tag")  # "off" | "tag" | "block"
    max_prompt_chars: int = Field(default=64000, ge=256, le=1000000)
    max_tokens_cap: int = Field(default=4096, ge=16, le=128000)


class ObservabilityConfig(BaseModel):
    """Telemetry persistence, Prometheus export, and log directory."""

    model_config = ConfigDict(extra="forbid")

    sqlite_path: str | None = "runtime/gateway.sqlite3"
    log_dir: str | None = "runtime/logs"
    prometheus_enabled: bool = True
    recent_traces_limit: int = Field(default=100, ge=10, le=5000)


class GatewayConfig(BaseModel):
    """Top-level llmGateWay declarative configuration."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="llmgateway-local", min_length=1, max_length=120)
    server: ServerConfig = Field(default_factory=ServerConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    providers: list[ProviderConfig] = Field(default_factory=list)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    circuit_breaker: CircuitBreakerConfig = Field(default_factory=CircuitBreakerConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)
    guardrails: GuardrailsConfig = Field(default_factory=GuardrailsConfig)
    observability: ObservabilityConfig = Field(default_factory=ObservabilityConfig)

    @model_validator(mode="after")
    def _ensure_providers(self) -> GatewayConfig:
        if not self.providers:
            self.providers = [
                ProviderConfig(name="mock-primary", kind="mock_echo", priority=1, weight=100)
            ]
        names = [p.name for p in self.providers]
        if len(set(names)) != len(names):
            raise ValueError("Provider names must be unique")
        for alias, chain in self.routing.model_routes.items():
            unknown = [p for p in chain if p not in names]
            if unknown:
                raise ValueError(f"model_routes['{alias}'] references unknown providers: {unknown}")
        return self


def _parse_env_value(raw_value: str) -> str:
    """Parse a single .env value supporting single/double quotes and inline comments."""
    val = raw_value.strip()
    if not val:
        return ""
    if val.startswith('"'):
        chars: list[str] = []
        idx = 1
        length = len(val)
        while idx < length:
            ch = val[idx]
            if ch == "\\" and idx + 1 < length:
                nxt = val[idx + 1]
                if nxt in _DOUBLE_QUOTE_ESCAPES:
                    chars.append(_DOUBLE_QUOTE_ESCAPES[nxt])
                else:
                    chars.append("\\")
                    chars.append(nxt)
                idx += 2
                continue
            if ch == '"':
                return "".join(chars)
            chars.append(ch)
            idx += 1
        return "".join(chars)
    if val.startswith("'"):
        end = val.find("'", 1)
        if end != -1:
            return val[1:end]
        return val[1:]
    if val.startswith("#"):
        return ""
    return re.split(r"\s+#", val, maxsplit=1)[0].rstrip()


def parse_env_file(path: str | Path) -> dict[str, str]:
    """Parse a .env file into a key-value dict without mutating os.environ.

    Supports UTF-8-SIG BOM, blank lines, '#' comments, optional 'export ' prefix,
    and single/double quoted values with zero external dependencies.
    """
    env_path = Path(path)
    text = env_path.read_text(encoding="utf-8-sig")
    parsed: dict[str, str] = {}
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export") and len(stripped) > 6 and stripped[6].isspace():
            stripped = stripped[6:].lstrip()
        if "=" not in stripped:
            continue
        raw_key, raw_value = stripped.split("=", 1)
        key = raw_key.strip()
        if not key or not _ENV_KEY_RE.fullmatch(key):
            continue
        parsed[key] = _parse_env_value(raw_value)
    return parsed


def load_env_file(
    path: str | Path = ".env",
    *,
    override: bool = False,
    missing_ok: bool = True,
) -> dict[str, str]:
    """Load key=value pairs from a .env file into os.environ.

    When override=False (default), existing process environment variables always take precedence.
    Returns a dict containing only the keys that were written to os.environ.
    """
    env_path = Path(path)
    if not env_path.is_file():
        if missing_ok:
            return {}
        raise FileNotFoundError(f"Environment file not found: {env_path}")
    parsed = parse_env_file(env_path)
    applied: dict[str, str] = {}
    for key, value in parsed.items():
        if override or key not in os.environ:
            os.environ[key] = value
            applied[key] = value
    return applied


def discover_default_env_files(
    *,
    config_path: str | Path | None = None,
    cwd: Path | None = None,
) -> list[Path]:
    """Locate existing default .env files from CWD and project root in priority order."""
    candidates: list[Path] = []
    base_cwd = cwd if cwd is not None else Path.cwd()
    candidates.append(base_cwd / ".env")

    if config_path is not None:
        cfg_parent = Path(config_path).resolve().parent
        candidates.append(cfg_parent / ".env")
        candidates.append(cfg_parent.parent / ".env")

    repo_root = Path(__file__).resolve().parents[2]
    if (repo_root / "pyproject.toml").is_file():
        candidates.append(repo_root / ".env")

    found: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        if candidate.is_file():
            found.append(resolved)
    return found


def load_default_env_files(
    *,
    config_path: str | Path | None = None,
    cwd: Path | None = None,
    override: bool = False,
) -> list[Path]:
    """Auto-load default .env files from CWD/project root without overriding process env vars."""
    loaded_files: list[Path] = []
    for env_path in discover_default_env_files(config_path=config_path, cwd=cwd):
        load_env_file(env_path, override=override, missing_ok=True)
        loaded_files.append(env_path)
    return loaded_files


def load_gateway_config(
    path: str | Path,
    *,
    env_file: str | Path | None = None,
    auto_load_env: bool = True,
) -> GatewayConfig:
    """Load and validate a YAML or JSON gateway config file."""
    p = Path(path)
    if env_file is not None:
        load_env_file(env_file, override=False, missing_ok=False)
    elif auto_load_env:
        load_default_env_files(config_path=p, override=False)
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid gateway config {p}: expected mapping at root")
    return GatewayConfig.model_validate(raw)
