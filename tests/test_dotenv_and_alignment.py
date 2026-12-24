"""Tests for native .env loading, CLI --env-file, and tri-project config/docs alignment."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from llmgateway import cli
from llmgateway.app import create_gateway_app
from llmgateway.config import (
    GatewayConfig,
    ObservabilityConfig,
    load_env_file,
    load_gateway_config,
    parse_env_file,
)
from llmgateway.resilience import CircuitBreakerRegistry
from llmgateway.routing import ModelRouter

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIGS_DIR = REPO_ROOT / "configs"

runner = CliRunner()


def test_parse_and_load_env_file_supports_bom_comments_exports_quotes_and_override_false(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native .env loader handles BOM, comments, export prefix, quotes, and override=False."""
    env_path = tmp_path / ".env"
    content = (
        "\ufeff"
        "# Leading comment\n"
        "\n"
        "  # Indented comment\n"
        "DEEP_API_KEY=from-dotenv-deep\n"
        "export QIWEN_API_KEY=\"from-dotenv-qwen\" # trailing comment\n"
        "export\tORDERAGENT_GATEWAY_KEY='single-quoted#keep' # inline comment\n"
        "export_prefixed=keep-export-key\n"
        "DOUBLE_ESCAPED=\"line1\\nline2\\t\\\"quoted\\\"\\\\slash\"\n"
        "SINGLE_LITERAL='line1\\nliteral#hash'\n"
        "URL_WITH_HASH=http://127.0.0.1:9000/v1#frag\n"
        "UNQUOTED_INLINE=plain-value # comment after whitespace\n"
        "DEEP-SEEK=deepseek-v4-flash\n"
        "EMPTY_PLAIN=\n"
        "EMPTY_QUOTED=\"\"\n"
        "EMPTY_COMMENT= # only comment\n"
        "MALFORMED_LINE_WITHOUT_EQUALS\n"
    )
    env_path.write_bytes(content.encode("utf-8"))

    parsed = parse_env_file(env_path)
    assert parsed["DEEP_API_KEY"] == "from-dotenv-deep"
    assert parsed["QIWEN_API_KEY"] == "from-dotenv-qwen"
    assert parsed["ORDERAGENT_GATEWAY_KEY"] == "single-quoted#keep"
    assert parsed["export_prefixed"] == "keep-export-key"
    assert parsed["DOUBLE_ESCAPED"] == 'line1\nline2\t"quoted"\\slash'
    assert parsed["SINGLE_LITERAL"] == "line1\\nliteral#hash"
    assert parsed["URL_WITH_HASH"] == "http://127.0.0.1:9000/v1#frag"
    assert parsed["UNQUOTED_INLINE"] == "plain-value"
    assert parsed["DEEP-SEEK"] == "deepseek-v4-flash"
    assert parsed["EMPTY_PLAIN"] == ""
    assert parsed["EMPTY_QUOTED"] == ""
    assert parsed["EMPTY_COMMENT"] == ""
    assert "MALFORMED_LINE_WITHOUT_EQUALS" not in parsed

    for key in parsed:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DEEP_API_KEY", "already-in-process-env")

    applied = load_env_file(env_path, override=False)
    assert "DEEP_API_KEY" not in applied
    assert os.environ["DEEP_API_KEY"] == "already-in-process-env"
    assert applied["QIWEN_API_KEY"] == "from-dotenv-qwen"
    assert os.environ["QIWEN_API_KEY"] == "from-dotenv-qwen"
    assert os.environ["ORDERAGENT_GATEWAY_KEY"] == "single-quoted#keep"

    overridden = load_env_file(env_path, override=True)
    assert overridden["DEEP_API_KEY"] == "from-dotenv-deep"
    assert os.environ["DEEP_API_KEY"] == "from-dotenv-deep"


def test_load_env_file_missing_behavior(tmp_path: Path) -> None:
    """Missing .env returns {} when missing_ok=True and raises FileNotFoundError otherwise."""
    missing = tmp_path / "does_not_exist.env"
    assert load_env_file(missing, missing_ok=True) == {}
    with pytest.raises(FileNotFoundError):
        load_env_file(missing, missing_ok=False)


def test_load_gateway_config_auto_loads_cwd_and_project_root_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """load_gateway_config auto-loads .env from CWD/project root and honors explicit env_file."""
    project_dir = tmp_path / "proj"
    cfg_dir = project_dir / "configs"
    cfg_dir.mkdir(parents=True)
    cfg_file = cfg_dir / "gw.yaml"
    cfg_file.write_text("name: dotenv-auto-test\n", encoding="utf-8")

    (project_dir / ".env").write_text(
        "TEST_GW_PROJECT_KEY=from-project-root\nTEST_GW_SHARED=from-project\n",
        encoding="utf-8",
    )

    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    (other_cwd / ".env").write_text(
        "TEST_GW_SHARED=from-cwd\nTEST_GW_CWD_KEY=from-cwd-only\n",
        encoding="utf-8",
    )

    for key in ("TEST_GW_PROJECT_KEY", "TEST_GW_SHARED", "TEST_GW_CWD_KEY", "TEST_GW_EXPLICIT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(other_cwd)

    cfg = load_gateway_config(cfg_file)
    assert cfg.name == "dotenv-auto-test"
    # CWD .env wins over project-root .env, while project-root fills missing keys
    assert os.environ["TEST_GW_SHARED"] == "from-cwd"
    assert os.environ["TEST_GW_CWD_KEY"] == "from-cwd-only"
    assert os.environ["TEST_GW_PROJECT_KEY"] == "from-project-root"

    # Explicit env_file is isolated from CWD .env and fails fast if missing
    explicit_env = tmp_path / "custom.env"
    explicit_env.write_text("TEST_GW_EXPLICIT=from-explicit\n", encoding="utf-8")
    monkeypatch.delenv("TEST_GW_CWD_KEY", raising=False)
    monkeypatch.delenv("TEST_GW_EXPLICIT", raising=False)

    load_gateway_config(cfg_file, env_file=explicit_env)
    assert os.environ["TEST_GW_EXPLICIT"] == "from-explicit"
    assert "TEST_GW_CWD_KEY" not in os.environ

    with pytest.raises(FileNotFoundError):
        load_gateway_config(cfg_file, env_file=tmp_path / "missing.env")


def test_cli_serve_and_validate_env_file_option_never_leaks_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`serve --env-file` and `validate --env-file` load env with override=False and zero leaks."""
    env_file = tmp_path / "custom.env"
    secret_deep = "sk-test-dotenv-deep-secret-99999"
    secret_qwen = "sk-test-dotenv-qwen-secret-88888"
    secret_orderagent = "gw-test-dotenv-orderagent-77777"
    secret_stress = "gw-test-dotenv-stress-66666"
    env_file.write_text(
        f"DEEP_API_KEY={secret_deep}\n"
        f"QIWEN_API_KEY={secret_qwen}\n"
        f"ORDERAGENT_GATEWAY_KEY={secret_orderagent}\n"
        f"LLM_GATEWAY_API_KEY={secret_stress}\n",
        encoding="utf-8",
    )

    for key in ("DEEP_API_KEY", "QIWEN_API_KEY", "ORDERAGENT_GATEWAY_KEY", "LLM_GATEWAY_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DEEP_API_KEY", "process-env-wins-secret")

    cfg_path = CONFIGS_DIR / "gateway_orderagent_deepseek.yaml"
    val_res = runner.invoke(cli.app, ["validate", str(cfg_path), "--env-file", str(env_file)])
    assert val_res.exit_code == 0, val_res.output
    assert "VALID" in val_res.output
    assert os.environ["DEEP_API_KEY"] == "process-env-wins-secret"
    assert os.environ["QIWEN_API_KEY"] == secret_qwen
    assert os.environ["ORDERAGENT_GATEWAY_KEY"] == secret_orderagent
    assert os.environ["LLM_GATEWAY_API_KEY"] == secret_stress
    for secret in (
        secret_deep,
        secret_qwen,
        secret_orderagent,
        secret_stress,
        "process-env-wins-secret",
    ):
        assert secret not in val_res.output

    # Missing --env-file fails cleanly on both validate and serve
    missing_env = tmp_path / "nope.env"
    bad_val = runner.invoke(cli.app, ["validate", str(cfg_path), "--env-file", str(missing_env)])
    assert bad_val.exit_code == 1
    assert "Failed to load env file" in bad_val.output

    bad_serve = runner.invoke(
        cli.app,
        ["serve", "--config", str(cfg_path), "--env-file", str(missing_env)],
    )
    assert bad_serve.exit_code == 1
    assert "Failed to load env file" in bad_serve.output

    # `serve --env-file` loads env before app creation and never leaks secrets in startup banner
    for key in ("DEEP_API_KEY", "QIWEN_API_KEY", "ORDERAGENT_GATEWAY_KEY", "LLM_GATEWAY_API_KEY"):
        monkeypatch.delenv(key, raising=False)

    captured: dict[str, Any] = {}
    fake_app_module = ModuleType("llmgateway.app")

    def fake_create_gateway_app(cfg: GatewayConfig) -> Any:
        captured["cfg"] = cfg
        captured["resolved_deep"] = cfg.providers[0].resolve_api_key()
        captured["resolved_qwen"] = cfg.providers[1].resolve_api_key()
        captured["resolved_keys"] = {k.key_id: k.resolve_secret() for k in cfg.auth.keys}
        return object()

    fake_app_module.create_gateway_app = fake_create_gateway_app  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "llmgateway.app", fake_app_module)
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, *, host, port: None)

    serve_res = runner.invoke(
        cli.app,
        ["serve", "--config", str(cfg_path), "--env-file", str(env_file)],
    )
    assert serve_res.exit_code == 0, serve_res.output
    assert captured["resolved_deep"] == secret_deep
    assert captured["resolved_qwen"] == secret_qwen
    assert captured["resolved_keys"]["orderagent-prod"] == secret_orderagent
    assert captured["resolved_keys"]["agentstress-client"] == secret_stress
    for secret in (secret_deep, secret_qwen, secret_orderagent, secret_stress):
        assert secret not in serve_res.output


def test_cli_configs_validate_and_serve_auto_load_cwd_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`configs`, `validate`, and `serve` auto-load CWD .env with override=False."""
    (tmp_path / ".env").write_text(
        "TEST_CLI_AUTO_ENV=loaded-from-cwd\nTEST_CLI_KEEP_ENV=should-not-override\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("TEST_CLI_AUTO_ENV", raising=False)
    monkeypatch.setenv("TEST_CLI_KEEP_ENV", "existing-process-value")
    monkeypatch.chdir(tmp_path)

    res = runner.invoke(cli.app, ["configs", "--dir", str(CONFIGS_DIR)])
    assert res.exit_code == 0, res.output
    assert os.environ["TEST_CLI_AUTO_ENV"] == "loaded-from-cwd"
    assert os.environ["TEST_CLI_KEEP_ENV"] == "existing-process-value"

    monkeypatch.delenv("TEST_CLI_AUTO_ENV", raising=False)
    val_res = runner.invoke(
        cli.app,
        ["validate", str(CONFIGS_DIR / "gateway_local_mock.yaml")],
    )
    assert val_res.exit_code == 0, val_res.output
    assert os.environ["TEST_CLI_AUTO_ENV"] == "loaded-from-cwd"
    assert os.environ["TEST_CLI_KEEP_ENV"] == "existing-process-value"

    monkeypatch.delenv("TEST_CLI_AUTO_ENV", raising=False)
    fake_app_module = ModuleType("llmgateway.app")
    fake_app_module.create_gateway_app = lambda cfg: object()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "llmgateway.app", fake_app_module)
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, *, host, port: None)

    serve_res = runner.invoke(cli.app, ["serve"])
    assert serve_res.exit_code == 0, serve_res.output
    assert os.environ["TEST_CLI_AUTO_ENV"] == "loaded-from-cwd"
    assert os.environ["TEST_CLI_KEEP_ENV"] == "existing-process-value"


def test_env_example_documents_all_trilogy_vars_with_zero_real_secrets() -> None:
    """Repo root .env.example must document required keys without any real API secrets."""
    env_example = REPO_ROOT / ".env.example"
    assert env_example.is_file(), "Missing .env.example in repo root"
    raw = env_example.read_text(encoding="utf-8")
    parsed = parse_env_file(env_example)

    expected_keys = {
        "LLMGATEWAY_CONFIG",
        "DEEP_API_KEY",
        "QIWEN_API_KEY",
        "ORDERAGENT_GATEWAY_KEY",
        "LLM_GATEWAY_API_KEY",
        "LLMGATEWAY_ADMIN_KEY",
    }
    assert expected_keys.issubset(parsed.keys())
    assert parsed["DEEP_API_KEY"] == ""
    assert parsed["QIWEN_API_KEY"] == ""
    assert parsed["LLMGATEWAY_ADMIN_KEY"] == ""
    assert "sk-" not in raw


def test_orderagent_deepseek_config_trilogy_models_keys_and_routing() -> None:
    """gateway_orderagent_deepseek.yaml supports legacy + live models and both tenants."""
    cfg = load_gateway_config(CONFIGS_DIR / "gateway_orderagent_deepseek.yaml", auto_load_env=False)
    providers = {p.name: p for p in cfg.providers}
    keys = {k.key_id: k for k in cfg.auth.keys}

    assert set(keys.keys()) >= {"orderagent-prod", "agentstress-client"}
    assert keys["orderagent-prod"].api_key_env == "ORDERAGENT_GATEWAY_KEY"
    assert keys["orderagent-prod"].tenant == "orderagent"
    assert keys["agentstress-client"].api_key_env == "LLM_GATEWAY_API_KEY"
    assert keys["agentstress-client"].tenant == "agentstress"

    expected_models = {
        "orderagent-default",
        "deepseek-v4-flash",
        "deepseek-chat",
        "deepseek-reasoner",
        "qwen3.8-flash",
        "qwen-plus",
    }
    for key_cfg in (keys["orderagent-prod"], keys["agentstress-client"]):
        assert expected_models.issubset(set(key_cfg.allowed_models))

    deepseek = providers["deepseek-primary"]
    qwen = providers["qwen-backup"]
    assert deepseek.resolve_model("deepseek-v4-flash") == "deepseek-v4-flash"
    assert deepseek.resolve_model("deepseek-chat") == "deepseek-chat"
    assert deepseek.resolve_model("deepseek-reasoner") == "deepseek-reasoner"
    assert qwen.resolve_model("deepseek-v4-flash") == "qwen3.8-flash"
    assert qwen.resolve_model("qwen3.8-flash") == "qwen3.8-flash"
    assert qwen.resolve_model("deepseek-chat") == "qwen-plus"
    assert qwen.resolve_model("qwen-plus") == "qwen-plus"

    assert cfg.routing.model_routes["deepseek-v4-flash"] == [
        "deepseek-primary",
        "qwen-backup",
        "emergency-mock",
    ]
    assert cfg.routing.model_routes["deepseek-chat"] == [
        "deepseek-primary",
        "qwen-backup",
        "emergency-mock",
    ]
    assert cfg.routing.model_routes["qwen3.8-flash"] == [
        "qwen-backup",
        "emergency-mock",
    ]
    assert cfg.routing.model_routes["qwen-plus"] == [
        "qwen-backup",
        "emergency-mock",
    ]

    breakers = CircuitBreakerRegistry(cfg.providers, cfg.circuit_breaker)
    router = ModelRouter(cfg.providers, cfg.routing, breakers)
    assert [p.name for p in router.select_candidates("deepseek-v4-flash")] == [
        "deepseek-primary",
        "qwen-backup",
    ]
    assert [p.name for p in router.select_candidates("deepseek-chat")] == [
        "deepseek-primary",
        "qwen-backup",
    ]
    assert [p.name for p in router.select_candidates("qwen3.8-flash")] == ["qwen-backup"]
    assert [p.name for p in router.select_candidates("qwen-plus")] == ["qwen-backup"]


@pytest.mark.asyncio
async def test_tri_project_demo_routes_deepseek_v4_flash_and_enforces_allowlist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gateway_tri_project_demo.yaml serves deepseek-v4-flash cleanly for OrderAgent/agentStress."""
    monkeypatch.setenv("LLM_GATEWAY_API_KEY", "gw-agentstress-test-key")
    monkeypatch.delenv("LLMGATEWAY_ADMIN_KEY", raising=False)

    cfg = load_gateway_config(CONFIGS_DIR / "gateway_tri_project_demo.yaml", auto_load_env=False)
    by_name = {p.name: p for p in cfg.providers}
    assert by_name["mock-primary"].resolve_model("deepseek-v4-flash") == "deepseek-v4-flash"
    assert by_name["mock-backup"].resolve_model("deepseek-v4-flash") == "deepseek-v4-flash"
    assert cfg.routing.model_routes["deepseek-v4-flash"] == ["mock-primary", "mock-backup"]

    # Also verify local_mock and chaos_failover support deepseek-v4-flash
    for preset in ("gateway_local_mock.yaml", "gateway_chaos_failover.yaml"):
        preset_cfg = load_gateway_config(CONFIGS_DIR / preset, auto_load_env=False)
        assert "deepseek-v4-flash" in preset_cfg.routing.model_routes
        for provider in preset_cfg.providers:
            assert provider.resolve_model("deepseek-v4-flash") == "deepseek-v4-flash"

    test_cfg = cfg.model_copy(
        update={
            "observability": ObservabilityConfig(
                sqlite_path=str(tmp_path / "tri.sqlite3"),
                log_dir=str(tmp_path / "logs"),
            ),
            "providers": [
                p.model_copy(
                    update={"mock_latency_ms": 1.0, "mock_jitter_ms": 0.0, "mock_ttft_ms": 1.0}
                )
                for p in cfg.providers
            ],
        }
    )
    app = create_gateway_app(test_cfg)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw.test") as client:
            models_resp = await client.get("/v1/models")
            assert models_resp.status_code == 200
            model_ids = {m["id"] for m in models_resp.json()["data"]}
            assert "deepseek-v4-flash" in model_ids

            resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer gw-agentstress-test-key"},
                json={
                    "model": "deepseek-v4-flash",
                    "temperature": 0.0,
                    "messages": [{"role": "user", "content": "耳机左耳没声音怎么排查"}],
                },
            )
            assert resp.status_code == 200, resp.text
            assert resp.headers["x-gateway-provider"] == "mock-primary"
            assert resp.headers["x-gateway-model"] == "deepseek-v4-flash"

            ov = await client.get("/admin/overview")
            assert ov.status_code == 200
            tenants = {t["tenant"]: t for t in ov.json()["tenants"]}
            assert tenants["agentstress"]["requests"] == 1


@pytest.mark.asyncio
async def test_orderagent_deepseek_allowlist_blocks_unlisted_model_when_auth_enabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When require_api_key=True, virtual keys permit deepseek-v4-flash and reject unlisted ones."""
    monkeypatch.setenv("ORDERAGENT_GATEWAY_KEY", "gw-oa-strict-key")
    monkeypatch.setenv("LLM_GATEWAY_API_KEY", "gw-as-strict-key")
    monkeypatch.delenv("LLMGATEWAY_ADMIN_KEY", raising=False)

    cfg = load_gateway_config(CONFIGS_DIR / "gateway_orderagent_deepseek.yaml", auto_load_env=False)
    # Swap enabled provider to emergency-mock for offline ASGI verification of auth & allowlist
    updated_providers = []
    for p in cfg.providers:
        if p.name == "emergency-mock":
            updated_providers.append(
                p.model_copy(
                    update={
                        "enabled": True,
                        "mock_latency_ms": 1.0,
                        "mock_jitter_ms": 0.0,
                        "mock_ttft_ms": 1.0,
                    }
                )
            )
        else:
            updated_providers.append(p.model_copy(update={"enabled": False}))

    strict_cfg = cfg.model_copy(
        update={
            "auth": cfg.auth.model_copy(update={"require_api_key": True}),
            "providers": updated_providers,
            "observability": ObservabilityConfig(
                sqlite_path=str(tmp_path / "strict.sqlite3"),
                log_dir=str(tmp_path / "logs"),
            ),
        }
    )
    app = create_gateway_app(strict_cfg)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw.test") as client:
            ok = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer gw-oa-strict-key"},
                json={
                    "model": "deepseek-v4-flash",
                    "messages": [{"role": "user", "content": "ping"}],
                },
            )
            assert ok.status_code == 200, ok.text

            forbidden = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer gw-as-strict-key"},
                json={
                    "model": "gpt-99-unlisted",
                    "messages": [{"role": "user", "content": "ping"}],
                },
            )
            assert forbidden.status_code == 403


def test_compose_yaml_and_docs_env_var_alignment() -> None:
    """compose.yaml passes trilogy keys + optional env_file; docs use aligned env var names."""
    compose_doc = yaml.safe_load((REPO_ROOT / "compose.yaml").read_text(encoding="utf-8"))
    svc = compose_doc["services"]["llmgateway"]

    env_files = svc.get("env_file", [])
    assert any(
        isinstance(item, dict) and item.get("path") == ".env" and item.get("required") is False
        for item in env_files
    )

    env_map = svc["environment"]
    for key in (
        "LLMGATEWAY_CONFIG",
        "DEEP_API_KEY",
        "QIWEN_API_KEY",
        "ORDERAGENT_GATEWAY_KEY",
        "LLM_GATEWAY_API_KEY",
        "LLMGATEWAY_ADMIN_KEY",
    ):
        assert key in env_map

    for rel_path in (
        "docs/DESIGN_AND_GUIDE.md",
        "docs/team_report/04_OPERATIONS_AND_DEMO_PLAYBOOK.md",
    ):
        text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        assert "DEEPSEEK_API_KEY" not in text, f"Stale DEEPSEEK_API_KEY in {rel_path}"
        assert "QWEN_API_KEY" not in text, f"Stale QWEN_API_KEY in {rel_path}"
        assert "LLMGATEWAY_ORDERAGENT_KEY" not in text, (
            f"Stale LLMGATEWAY_ORDERAGENT_KEY in {rel_path}"
        )
        assert "DEEP_API_KEY" in text
        assert "QIWEN_API_KEY" in text
        assert "ORDERAGENT_GATEWAY_KEY" in text
