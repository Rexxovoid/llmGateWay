"""Tests for the Rich Typer CLI, 4 preset YAML configs, CI workflow, and Docker packaging."""

from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from llmgateway import cli
from llmgateway.config import GatewayConfig, load_gateway_config
from llmgateway.models import (
    CacheStatsSnapshot,
    GatewayOverviewSnapshot,
    ProviderStatusSnapshot,
    TenantUsageSnapshot,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIGS_DIR = REPO_ROOT / "configs"
EXPECTED_CONFIG_FILES = (
    "gateway_local_mock.yaml",
    "gateway_orderagent_deepseek.yaml",
    "gateway_chaos_failover.yaml",
    "gateway_tri_project_demo.yaml",
)

runner = CliRunner()


def _install_mock_http_client(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> None:
    """Patch cli._build_http_client to return an httpx.Client backed by MockTransport."""
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        cli,
        "_build_http_client",
        lambda timeout: httpx.Client(transport=transport, timeout=timeout),
    )


@pytest.mark.parametrize("filename", EXPECTED_CONFIG_FILES)
def test_preset_configs_load_via_load_gateway_config(filename: str) -> None:
    """Every preset YAML config must validate cleanly against GatewayConfig."""
    path = CONFIGS_DIR / filename
    assert path.is_file(), f"Missing preset config: {path}"
    cfg = load_gateway_config(path)
    assert isinstance(cfg, GatewayConfig)
    assert len(cfg.providers) >= 2
    assert cfg.server.port == 9000


def test_local_mock_config_semantics() -> None:
    """Verify gateway_local_mock.yaml matches local zero-cost dev/stress requirements."""
    cfg = load_gateway_config(CONFIGS_DIR / "gateway_local_mock.yaml")
    by_name = {p.name: p for p in cfg.providers}

    assert "mock-primary" in by_name
    assert "mock-backup" in by_name
    assert by_name["mock-primary"].priority == 1
    assert by_name["mock-primary"].mock_latency_ms == 20.0
    assert by_name["mock-backup"].priority == 2
    assert by_name["mock-backup"].mock_latency_ms == 35.0
    assert cfg.routing.model_routes["orderagent-default"] == ["mock-primary", "mock-backup"]
    assert cfg.routing.model_routes["deepseek-chat"] == ["mock-primary", "mock-backup"]
    assert cfg.cache.enabled is True
    assert cfg.cache.semantic_enabled is True
    assert cfg.guardrails.pii_redaction_enabled is True
    assert cfg.auth.default_rpm_limit >= 1000
    assert cfg.auth.default_tpm_limit >= 1_000_000


def test_orderagent_deepseek_config_semantics() -> None:
    """Verify gateway_orderagent_deepseek.yaml configures DeepSeek, Qwen, and emergency mock."""
    cfg = load_gateway_config(CONFIGS_DIR / "gateway_orderagent_deepseek.yaml")
    by_name = {p.name: p for p in cfg.providers}

    deepseek = by_name["deepseek-primary"]
    assert deepseek.kind == "openai_compatible"
    assert deepseek.base_url == "https://api.deepseek.com"
    assert deepseek.api_key_env == "DEEP_API_KEY"
    assert deepseek.priority == 1

    qwen = by_name["qwen-backup"]
    assert qwen.kind == "openai_compatible"
    assert qwen.base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert qwen.chat_path == "/chat/completions"
    assert qwen.api_key_env == "QIWEN_API_KEY"
    assert qwen.priority == 2

    emergency = by_name["emergency-mock"]
    assert emergency.kind == "mock_echo"
    assert emergency.priority == 3
    assert emergency.enabled is False

    assert cfg.routing.strategy == "priority_failover"
    assert cfg.cache.enabled is True
    assert cfg.cache.semantic_enabled is True
    assert cfg.guardrails.pii_redaction_enabled is True
    assert cfg.observability.sqlite_path is not None


def test_chaos_failover_config_semantics() -> None:
    """Verify gateway_chaos_failover.yaml configures fault injection and circuit breaking."""
    cfg = load_gateway_config(CONFIGS_DIR / "gateway_chaos_failover.yaml")
    by_name = {p.name: p for p in cfg.providers}

    unstable = by_name["mock-unstable-primary"]
    healthy = by_name["mock-healthy-backup"]

    assert unstable.priority == 1
    assert unstable.mock_fault_rate == pytest.approx(0.6)
    assert healthy.priority == 2
    assert healthy.mock_fault_rate == pytest.approx(0.0)
    assert cfg.circuit_breaker.enabled is True
    assert cfg.circuit_breaker.failure_threshold == 3
    assert cfg.circuit_breaker.recovery_timeout_seconds == pytest.approx(10.0)


def test_tri_project_demo_config_semantics() -> None:
    """Verify gateway_tri_project_demo.yaml settings for live tri-project benchmarking."""
    cfg = load_gateway_config(CONFIGS_DIR / "gateway_tri_project_demo.yaml")
    by_name = {p.name: p for p in cfg.providers}

    assert cfg.server.port == 9000
    assert cfg.auth.require_api_key is False
    demo_keys = {k.resolve_secret() for k in cfg.auth.keys}
    assert "gw-orderagent-demo" in demo_keys

    primary = by_name["mock-primary"]
    assert primary.mock_latency_ms == pytest.approx(25.0)
    assert primary.mock_ttft_ms == pytest.approx(10.0)
    assert "mock-backup" in by_name
    assert cfg.cache.enabled is True
    assert cfg.cache.semantic_enabled is True
    assert cfg.guardrails.pii_redaction_enabled is True
    assert cfg.observability.sqlite_path is not None
    assert cfg.observability.log_dir == "runtime/logs"


@pytest.mark.parametrize("filename", EXPECTED_CONFIG_FILES)
def test_cli_validate_command_succeeds_for_all_presets(filename: str) -> None:
    """`llmgateway validate <file>` should exit 0 and print structured summary tables."""
    config_path = CONFIGS_DIR / filename
    result = runner.invoke(cli.app, ["validate", str(config_path)])
    assert result.exit_code == 0, result.output
    assert "VALID" in result.output
    assert "Providers" in result.output
    assert "Model Routes" in result.output
    assert "Cache" in result.output
    assert "Guardrails" in result.output


def test_cli_validate_redacts_inline_secrets_and_fails_on_invalid_config(tmp_path: Path) -> None:
    """`validate` must never echo raw API keys and must exit 1 for malformed configs."""
    secret_value = "sk-super-secret-value-never-print"
    valid_with_secret = tmp_path / "with_secret.yaml"
    valid_with_secret.write_text(
        yaml.safe_dump(
            {
                "name": "secret-check",
                "auth": {
                    "keys": [
                        {
                            "key_id": "tenant-a",
                            "api_key": secret_value,
                            "tenant": "acme",
                        }
                    ]
                },
                "providers": [
                    {
                        "name": "upstream-a",
                        "kind": "openai_compatible",
                        "api_key": secret_value,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    ok_res = runner.invoke(cli.app, ["validate", str(valid_with_secret)])
    assert ok_res.exit_code == 0, ok_res.output
    assert secret_value not in ok_res.output
    assert "redacted" in ok_res.output

    invalid_file = tmp_path / "broken.yaml"
    invalid_file.write_text("unknown_top_level_key: true\n", encoding="utf-8")
    bad_res = runner.invoke(cli.app, ["validate", str(invalid_file)])
    assert bad_res.exit_code == 1
    assert "INVALID" in bad_res.output

    missing_res = runner.invoke(cli.app, ["validate", str(tmp_path / "missing.yaml")])
    assert missing_res.exit_code == 1


def test_cli_configs_command_lists_valid_and_invalid_configs(tmp_path: Path) -> None:
    """`llmgateway configs --dir` should display VALID/INVALID status for YAML files."""
    repo_res = runner.invoke(cli.app, ["configs", "--dir", str(CONFIGS_DIR)])
    assert repo_res.exit_code == 0, repo_res.output
    for filename in EXPECTED_CONFIG_FILES:
        assert filename in repo_res.output
    assert "VALID" in repo_res.output

    (tmp_path / "a_good.yaml").write_text("name: good-gw\n", encoding="utf-8")
    (tmp_path / "b_bad.yaml").write_text("server:\n  port: 999999\n", encoding="utf-8")
    mixed_res = runner.invoke(cli.app, ["configs", "--dir", str(tmp_path)])
    assert mixed_res.exit_code == 0, mixed_res.output
    assert "a_good.yaml" in mixed_res.output
    assert "b_bad.yaml" in mixed_res.output
    assert "VALID" in mixed_res.output
    assert "INVALID" in mixed_res.output

    missing_dir_res = runner.invoke(cli.app, ["configs", "--dir", str(tmp_path / "nope")])
    assert missing_dir_res.exit_code == 1


def test_cli_serve_applies_overrides_and_lazy_imports_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`llmgateway serve` should apply CLI overrides, print banner, and invoke uvicorn.run."""
    captured: dict[str, Any] = {}
    sentinel_app = object()

    fake_app_module = ModuleType("llmgateway.app")

    def fake_create_gateway_app(cfg: GatewayConfig) -> Any:
        captured["cfg"] = cfg
        return sentinel_app

    fake_app_module.create_gateway_app = fake_create_gateway_app  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "llmgateway.app", fake_app_module)

    def fake_uvicorn_run(asgi_app: Any, *, host: str, port: int) -> None:
        captured["uvicorn_app"] = asgi_app
        captured["uvicorn_host"] = host
        captured["uvicorn_port"] = port

    monkeypatch.setattr(cli.uvicorn, "run", fake_uvicorn_run)

    config_path = CONFIGS_DIR / "gateway_local_mock.yaml"
    result = runner.invoke(
        cli.app,
        [
            "serve",
            "--config",
            str(config_path),
            "--host",
            "0.0.0.0",
            "--port",
            "9123",
            "--no-cache",
            "--strategy",
            "least_latency",
        ],
    )

    assert result.exit_code == 0, result.output
    cfg: GatewayConfig = captured["cfg"]
    assert cfg.server.host == "0.0.0.0"
    assert cfg.server.port == 9123
    assert cfg.cache.enabled is False
    assert cfg.routing.strategy == "least_latency"
    assert captured["uvicorn_app"] is sentinel_app
    assert captured["uvicorn_host"] == "0.0.0.0"
    assert captured["uvicorn_port"] == 9123

    assert "/v1/chat/completions" in result.output
    assert "/dashboard" in result.output
    assert "/metrics" in result.output
    assert "mock-primary" in result.output
    assert "least_latency" in result.output


def test_cli_serve_defaults_and_invalid_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """`serve` without --config uses GatewayConfig defaults and rejects invalid strategy."""
    called: dict[str, Any] = {}
    fake_app_module = ModuleType("llmgateway.app")
    fake_app_module.create_gateway_app = lambda cfg: called.setdefault("cfg", cfg)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "llmgateway.app", fake_app_module)
    monkeypatch.setattr(
        cli.uvicorn,
        "run",
        lambda app, *, host, port: called.update({"host": host, "port": port}),
    )

    default_res = runner.invoke(cli.app, ["serve"])
    assert default_res.exit_code == 0, default_res.output
    assert isinstance(called["cfg"], GatewayConfig)
    assert called["host"] == "127.0.0.1"
    assert called["port"] == 9000

    bad_strategy = runner.invoke(cli.app, ["serve", "--strategy", "random_invalid"])
    assert bad_strategy.exit_code == 1
    assert "Invalid --strategy" in bad_strategy.output

    bad_config = runner.invoke(cli.app, ["serve", "--config", "does_not_exist.yaml"])
    assert bad_config.exit_code == 1


def test_cli_health_healthy_degraded_and_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    """`health` should exit 0 when healthy and exit 1 when degraded or unreachable."""

    def healthy_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://127.0.0.1:9000/api/health"
        return httpx.Response(
            200,
            json={
                "status": "ok",
                "gateway": "llmgateway-local-mock",
                "uptime_seconds": 42.5,
                "healthy_providers": 2,
            },
        )

    _install_mock_http_client(monkeypatch, healthy_handler)
    ok_res = runner.invoke(
        cli.app,
        ["health", "--url", "http://127.0.0.1:9000", "--timeout", "2.0"],
    )
    assert ok_res.exit_code == 0, ok_res.output
    assert "HEALTHY" in ok_res.output
    assert "200" in ok_res.output

    def degraded_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"status": "degraded", "open_circuits": 2})

    _install_mock_http_client(monkeypatch, degraded_handler)
    bad_res = runner.invoke(cli.app, ["health", "--url", "http://127.0.0.1:9000"])
    assert bad_res.exit_code == 1
    assert "UNHEALTHY" in bad_res.output

    def unreachable_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    _install_mock_http_client(monkeypatch, unreachable_handler)
    down_res = runner.invoke(cli.app, ["health", "--url", "http://127.0.0.1:9000"])
    assert down_res.exit_code == 1
    assert "UNREACHABLE" in down_res.output


def test_cli_stats_renders_tables_sends_admin_key_and_handles_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`stats` should render KPI, Circuit Breaker, Cache, and Tenant Cost tables."""
    captured_headers: dict[str, str] = {}
    sample_overview = GatewayOverviewSnapshot(
        status="ok",
        uptime_seconds=3665.0,
        inflight_requests=4,
        total_requests=250,
        total_errors=5,
        error_rate=0.02,
        p50_ms=22.4,
        p95_ms=58.1,
        p99_ms=94.7,
        avg_ttft_ms=11.3,
        total_tokens=128500,
        total_cost_usd=0.084215,
        routing_strategy="priority_failover",
        providers=[
            ProviderStatusSnapshot(
                name="mock-primary",
                kind="mock_echo",
                enabled=True,
                priority=1,
                weight=100,
                circuit_state="open",
                consecutive_failures=3,
                total_requests=100,
                total_failures=12,
                ewma_latency_ms=28.5,
                last_error="503 simulated outage",
                cooldown_remaining_seconds=6.2,
            ),
            ProviderStatusSnapshot(
                name="mock-backup",
                kind="mock_echo",
                enabled=True,
                priority=2,
                weight=100,
                circuit_state="closed",
                consecutive_failures=0,
                total_requests=150,
                total_failures=0,
                ewma_latency_ms=24.1,
            ),
        ],
        cache=CacheStatsSnapshot(
            enabled=True,
            exact_entries=40,
            semantic_entries=25,
            exact_hits=60,
            semantic_hits=20,
            misses=170,
            bypasses=5,
            evictions=2,
            hit_rate=0.32,
        ),
        tenants=[
            TenantUsageSnapshot(
                tenant="orderagent",
                requests=250,
                errors=5,
                cache_hits=80,
                prompt_tokens=80000,
                completion_tokens=48500,
                estimated_cost_usd=0.084215,
            )
        ],
    )

    def overview_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://127.0.0.1:9000/admin/overview"
        captured_headers.update(dict(request.headers))
        return httpx.Response(200, json=sample_overview.model_dump(mode="json"))

    _install_mock_http_client(monkeypatch, overview_handler)
    admin_secret = "admin-secret-token-xyz"
    ok_res = runner.invoke(
        cli.app,
        ["stats", "--url", "http://127.0.0.1:9000", "--admin-key", admin_secret],
    )
    assert ok_res.exit_code == 0, ok_res.output
    assert captured_headers.get("authorization") == f"Bearer {admin_secret}"
    assert captured_headers.get("x-admin-key") == admin_secret
    assert admin_secret not in ok_res.output

    assert "Gateway KPIs" in ok_res.output
    assert "Provider Circuit Breakers" in ok_res.output
    assert "Cache Telemetry" in ok_res.output
    assert "Tenant Usage & Cost" in ok_res.output
    assert "mock-primary" in ok_res.output
    assert "mock-backup" in ok_res.output
    assert "orderagent" in ok_res.output
    assert "OPEN" in ok_res.output
    assert "CLOSED" in ok_res.output

    def unauthorized_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="Unauthorized")

    _install_mock_http_client(monkeypatch, unauthorized_handler)
    unauth_res = runner.invoke(cli.app, ["stats", "--url", "http://127.0.0.1:9000"])
    assert unauth_res.exit_code == 1
    assert "401" in unauth_res.output

    def down_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    _install_mock_http_client(monkeypatch, down_handler)
    down_res = runner.invoke(cli.app, ["stats", "--url", "http://127.0.0.1:9000"])
    assert down_res.exit_code == 1
    assert "Unable to reach" in down_res.output


def test_ci_workflow_and_compose_yaml_parse_cleanly() -> None:
    """CI workflow and Docker Compose files must parse as valid YAML with expected structure."""
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    ci_raw = ci_path.read_text(encoding="utf-8")
    ci_doc = yaml.safe_load(ci_raw)
    assert isinstance(ci_doc, dict)
    triggers = ci_doc.get("on", ci_doc.get(True))
    assert isinstance(triggers, dict)
    assert "main" in triggers["push"]["branches"]
    assert "feat/**" in triggers["push"]["branches"]
    assert "main" in triggers["pull_request"]["branches"]

    jobs = ci_doc["jobs"]
    assert isinstance(jobs, dict) and len(jobs) >= 1
    job = next(iter(jobs.values()))
    assert job["runs-on"] == "ubuntu-latest"

    all_runs = "\n".join(step.get("run", "") for step in job["steps"] if isinstance(step, dict))
    assert "uv sync --locked" in all_runs
    assert "uv run ruff check src tests" in all_runs
    assert "uv run pytest -q" in all_runs
    for filename in EXPECTED_CONFIG_FILES:
        assert f"uv run llmgateway validate configs/{filename}" in all_runs
    assert "llmgateway serve --config configs/gateway_local_mock.yaml --port 9099" in all_runs
    for endpoint in ("/api/health", "/v1/models", "/v1/chat/completions", "/metrics"):
        assert endpoint in all_runs

    compose_path = REPO_ROOT / "compose.yaml"
    compose_doc = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    assert isinstance(compose_doc, dict)
    svc = compose_doc["services"]["llmgateway"]
    assert "127.0.0.1:9000:9000" in svc["ports"]
    assert any("./configs" in str(v) for v in svc["volumes"])
    assert any("./runtime" in str(v) for v in svc["volumes"])

    dockerfile_text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "python:3.12-slim" in dockerfile_text
    assert "USER llmgateway" in dockerfile_text
    assert "EXPOSE 9000" in dockerfile_text
    assert "/api/health" in dockerfile_text
    assert (REPO_ROOT / ".dockerignore").is_file()
