"""Rich Typer CLI for running, validating, and inspecting llmGateWay."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Annotated, Any, cast

import httpx
import typer
import uvicorn
from pydantic import ValidationError
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from llmgateway import __version__
from llmgateway.config import (
    GatewayConfig,
    ProviderConfig,
    load_default_env_files,
    load_env_file,
    load_gateway_config,
)
from llmgateway.models import GatewayOverviewSnapshot, RoutingStrategy

VALID_ROUTING_STRATEGIES: tuple[RoutingStrategy, ...] = (
    "priority_failover",
    "weighted_round_robin",
    "least_latency",
)
HEALTHY_STATUS_VALUES: frozenset[str] = frozenset({"ok", "healthy", "ready", "pass"})

app = typer.Typer(
    name="llmgateway",
    help="Enterprise OpenAI/DeepSeek-compatible AI Gateway.",
    no_args_is_help=True,
)


def _make_console() -> Console:
    """Create a Rich console bound to the active stdout stream.

    Uses the real terminal width for interactive TTYs and defaults to 120 columns
    for non-TTY pipes / CI logs unless COLUMNS is explicitly configured.
    """
    if not sys.stdout.isatty() and "COLUMNS" not in os.environ:
        return Console(width=120)
    return Console()


def _build_http_client(timeout: float) -> httpx.Client:
    """Construct a synchronous httpx client for CLI probes."""
    return httpx.Client(timeout=timeout)


def _create_gateway_app(cfg: GatewayConfig) -> Any:
    """Lazy-import and construct the ASGI gateway application."""
    from llmgateway.app import create_gateway_app

    return create_gateway_app(cfg)


def _load_cli_env(
    env_file: Path | None,
    *,
    config_path: Path | None,
    console: Console,
) -> list[Path]:
    """Load an explicit --env-file or auto-discover default .env files (override=False)."""
    if env_file is not None:
        try:
            load_env_file(env_file, override=False, missing_ok=False)
        except OSError as exc:
            console.print(f"[bold red]Failed to load env file '{env_file}':[/bold red] {exc}")
            raise typer.Exit(code=1) from exc
        return [env_file]
    return load_default_env_files(config_path=config_path, override=False)


def _format_provider_auth(provider: ProviderConfig) -> str:
    """Describe provider authentication source without ever leaking secrets."""
    if provider.api_key and provider.api_key.strip():
        return "inline (redacted)"
    if provider.api_key_env:
        return f"env:{provider.api_key_env}"
    return "none"


def _format_provider_endpoint(provider: ProviderConfig) -> str:
    """Summarize upstream endpoint or mock simulation profile."""
    if provider.kind == "mock_echo":
        return (
            f"mock {provider.mock_latency_ms:.0f}ms "
            f"(ttft {provider.mock_ttft_ms:.0f}ms, fault {provider.mock_fault_rate:.0%})"
        )
    base = provider.base_url.rstrip("/")
    path = provider.chat_path if provider.chat_path.startswith("/") else f"/{provider.chat_path}"
    return f"{base}{path}"


def _format_duration(seconds: float) -> str:
    """Format uptime seconds into a compact human-readable duration."""
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes}m {secs}s"
    if minutes > 0:
        return f"{minutes}m {secs}s"
    return f"{seconds:.1f}s"


def _circuit_state_badge(state: str) -> Text:
    """Render a color-coded circuit breaker state label."""
    normalized = state.lower()
    if normalized == "closed":
        return Text("CLOSED", style="bold green")
    if normalized == "half_open":
        return Text("HALF_OPEN", style="bold yellow")
    return Text(state.upper(), style="bold red")


def render_startup_banner(
    cfg: GatewayConfig,
    config_source: str,
    console: Console,
) -> None:
    """Render the gateway startup banner with endpoints, providers, and strategy."""
    listen_url = f"http://{cfg.server.host}:{cfg.server.port}"
    display_host = "127.0.0.1" if cfg.server.host in {"0.0.0.0", "::"} else cfg.server.host
    endpoint_base = f"http://{display_host}:{cfg.server.port}"

    info = Table.grid(padding=(0, 2))
    info.add_column(style="bold cyan", no_wrap=True)
    info.add_column()
    info.add_row("Gateway", f"{cfg.name} (v{__version__})")
    info.add_row("Config", config_source)
    info.add_row("Listening", listen_url)
    info.add_row("Chat API", f"{endpoint_base}/v1/chat/completions")
    info.add_row("Dashboard", f"{endpoint_base}/dashboard")
    info.add_row("Metrics", f"{endpoint_base}/metrics")
    info.add_row("Health", f"{endpoint_base}/api/health")
    info.add_row("Routing", f"{cfg.routing.strategy} (max_attempts={cfg.routing.max_attempts})")
    cache_mode = (
        f"enabled (semantic={'on' if cfg.cache.semantic_enabled else 'off'})"
        if cfg.cache.enabled
        else "disabled"
    )
    info.add_row("Cache", cache_mode)
    info.add_row(
        "Guardrails",
        f"pii_redaction={'on' if cfg.guardrails.pii_redaction_enabled else 'off'}, "
        f"injection={cfg.guardrails.prompt_injection_mode}",
    )

    console.print(
        Panel(
            info,
            title="[bold bright_white]llmGateWay Starting[/bold bright_white]",
            border_style="cyan",
            box=box.ROUNDED,
        )
    )

    providers_table = Table(
        title="Configured Providers",
        box=box.SIMPLE_HEAVY,
        header_style="bold magenta",
    )
    providers_table.add_column("Provider", style="bold", no_wrap=True)
    providers_table.add_column("Kind", no_wrap=True)
    providers_table.add_column("Enabled", no_wrap=True)
    providers_table.add_column("Priority", justify="right")
    providers_table.add_column("Weight", justify="right")
    providers_table.add_column("Default Model", no_wrap=True)
    providers_table.add_column("Target / Profile")

    for provider in cfg.providers:
        enabled_text = (
            Text("yes", style="green") if provider.enabled else Text("no", style="dim red")
        )
        providers_table.add_row(
            provider.name,
            provider.kind,
            enabled_text,
            str(provider.priority),
            str(provider.weight),
            provider.default_model,
            _format_provider_endpoint(provider),
        )
    console.print(providers_table)


def render_config_summary(
    cfg: GatewayConfig,
    config_path: Path,
    console: Console,
) -> None:
    """Render structured Rich tables summarizing a validated GatewayConfig."""
    header = Table.grid(padding=(0, 2))
    header.add_column(style="bold cyan", no_wrap=True)
    header.add_column()
    header.add_row("Status", "[bold green]VALID[/bold green]")
    header.add_row("File", str(config_path))
    header.add_row("Gateway Name", cfg.name)
    header.add_row(
        "Server",
        f"{cfg.server.host}:{cfg.server.port} "
        f"(timeout={cfg.server.request_timeout_seconds:g}s, "
        f"max_concurrent={cfg.server.max_concurrent_requests})",
    )
    header.add_row(
        "Routing",
        f"{cfg.routing.strategy} "
        f"(max_attempts={cfg.routing.max_attempts}, "
        f"retry_statuses={cfg.routing.retry_on_statuses})",
    )
    header.add_row(
        "Circuit Breaker",
        f"{'enabled' if cfg.circuit_breaker.enabled else 'disabled'} "
        f"(threshold={cfg.circuit_breaker.failure_threshold}, "
        f"recovery={cfg.circuit_breaker.recovery_timeout_seconds:g}s, "
        f"half_open_max={cfg.circuit_breaker.half_open_max_calls})",
    )
    console.print(Panel(header, title="Gateway Configuration Summary", border_style="green"))

    providers_table = Table(title="Providers", box=box.ROUNDED, header_style="bold cyan")
    providers_table.add_column("Name", style="bold", no_wrap=True)
    providers_table.add_column("Kind", no_wrap=True)
    providers_table.add_column("Enabled", no_wrap=True)
    providers_table.add_column("Priority", justify="right")
    providers_table.add_column("Weight", justify="right")
    providers_table.add_column("Default Model", no_wrap=True)
    providers_table.add_column("Auth", no_wrap=True)
    providers_table.add_column("Target / Profile")
    for provider in cfg.providers:
        providers_table.add_row(
            provider.name,
            provider.kind,
            "yes" if provider.enabled else "no",
            str(provider.priority),
            str(provider.weight),
            provider.default_model,
            _format_provider_auth(provider),
            _format_provider_endpoint(provider),
        )
    console.print(providers_table)

    routes_table = Table(title="Model Routes", box=box.ROUNDED, header_style="bold cyan")
    routes_table.add_column("Virtual Model Alias", style="bold")
    routes_table.add_column("Provider Failover Chain")
    if cfg.routing.model_routes:
        for alias, chain in cfg.routing.model_routes.items():
            routes_table.add_row(alias, " -> ".join(chain))
    else:
        routes_table.add_row("(default)", "All enabled providers by routing strategy")
    console.print(routes_table)

    limits_table = Table(
        title="Auth & Rate Limits",
        box=box.ROUNDED,
        header_style="bold cyan",
    )
    limits_table.add_column("Scope", style="bold")
    limits_table.add_column("Tenant")
    limits_table.add_column("RPM Limit", justify="right")
    limits_table.add_column("TPM Limit", justify="right")
    limits_table.add_column("Daily Budget", justify="right")
    limits_table.add_column("Notes")
    limits_table.add_row(
        "default",
        "default",
        f"{cfg.auth.default_rpm_limit:,}",
        f"{cfg.auth.default_tpm_limit:,}",
        f"${cfg.auth.default_daily_budget_usd:.2f}",
        f"require_api_key={cfg.auth.require_api_key}",
    )
    for key in cfg.auth.keys:
        source = (
            "inline (redacted)"
            if key.api_key and key.api_key.strip()
            else (f"env:{key.api_key_env}" if key.api_key_env else "unset")
        )
        role = "admin" if key.is_admin else "tenant"
        limits_table.add_row(
            key.key_id,
            key.tenant,
            f"{key.rpm_limit:,}",
            f"{key.tpm_limit:,}",
            f"${key.daily_budget_usd:.2f}",
            f"{role}, secret={source}",
        )
    console.print(limits_table)

    policy_table = Table(
        title="Cache, Guardrails & Observability",
        box=box.ROUNDED,
        header_style="bold cyan",
    )
    policy_table.add_column("Subsystem", style="bold")
    policy_table.add_column("Settings")
    policy_table.add_row(
        "Cache",
        f"enabled={cfg.cache.enabled}, exact_ttl={cfg.cache.exact_ttl_seconds:g}s, "
        f"max_entries={cfg.cache.max_entries}, semantic={cfg.cache.semantic_enabled} "
        f"(threshold={cfg.cache.semantic_threshold:.2f}, ttl={cfg.cache.semantic_ttl_seconds:g}s), "
        f"streaming={cfg.cache.cache_streaming}",
    )
    policy_table.add_row(
        "Guardrails",
        f"pii_redaction={cfg.guardrails.pii_redaction_enabled}, "
        f"prompt_injection={cfg.guardrails.prompt_injection_mode}, "
        f"max_prompt_chars={cfg.guardrails.max_prompt_chars:,}, "
        f"max_tokens_cap={cfg.guardrails.max_tokens_cap:,}",
    )
    policy_table.add_row(
        "Observability",
        f"sqlite={cfg.observability.sqlite_path or 'disabled'}, "
        f"log_dir={cfg.observability.log_dir or 'disabled'}, "
        f"prometheus={cfg.observability.prometheus_enabled}, "
        f"recent_traces={cfg.observability.recent_traces_limit}",
    )
    console.print(policy_table)


def render_overview_tables(
    overview: GatewayOverviewSnapshot,
    url: str,
    console: Console,
) -> None:
    """Render live KPI, Provider Circuit Breakers, Cache, and Tenant Cost tables."""
    status_badge = (
        "[bold green]OK[/bold green]"
        if overview.status == "ok"
        else "[bold yellow]DEGRADED[/bold yellow]"
    )

    kpi_table = Table(
        title=f"Gateway KPIs ({url})",
        box=box.ROUNDED,
        header_style="bold cyan",
    )
    kpi_table.add_column("Metric", style="bold")
    kpi_table.add_column("Value", justify="right")
    kpi_table.add_column("Metric", style="bold")
    kpi_table.add_column("Value", justify="right")
    ttft_str = f"{overview.avg_ttft_ms:.1f} ms" if overview.avg_ttft_ms is not None else "n/a"
    kpi_table.add_row(
        "Status",
        status_badge,
        "Routing Strategy",
        overview.routing_strategy,
    )
    kpi_table.add_row(
        "Uptime",
        _format_duration(overview.uptime_seconds),
        "In-Flight Requests",
        f"{overview.inflight_requests:,}",
    )
    kpi_table.add_row(
        "Total Requests",
        f"{overview.total_requests:,}",
        "Total Errors",
        f"{overview.total_errors:,} ({overview.error_rate:.2%})",
    )
    kpi_table.add_row(
        "Latency P50 / P95",
        f"{overview.p50_ms:.1f} / {overview.p95_ms:.1f} ms",
        "Latency P99 / Avg TTFT",
        f"{overview.p99_ms:.1f} ms / {ttft_str}",
    )
    kpi_table.add_row(
        "Total Tokens",
        f"{overview.total_tokens:,}",
        "Total Cost (USD)",
        f"${overview.total_cost_usd:.6f}",
    )
    console.print(kpi_table)

    cb_table = Table(
        title="Provider Circuit Breakers",
        box=box.ROUNDED,
        header_style="bold magenta",
    )
    cb_table.add_column("Provider", style="bold", no_wrap=True)
    cb_table.add_column("Kind", no_wrap=True)
    cb_table.add_column("Enabled", no_wrap=True)
    cb_table.add_column("Prio/Wt", justify="right", no_wrap=True)
    cb_table.add_column("Circuit", no_wrap=True)
    cb_table.add_column("Reqs / Fails", justify="right", no_wrap=True)
    cb_table.add_column("Streak", justify="right", no_wrap=True)
    cb_table.add_column("EWMA", justify="right", no_wrap=True)
    cb_table.add_column("Cooldown", justify="right", no_wrap=True)
    cb_table.add_column("Last Error")

    if overview.providers:
        for provider in overview.providers:
            cb_table.add_row(
                provider.name,
                provider.kind,
                "yes" if provider.enabled else "no",
                f"{provider.priority}/{provider.weight}",
                _circuit_state_badge(provider.circuit_state),
                f"{provider.total_requests:,} / {provider.total_failures:,}",
                str(provider.consecutive_failures),
                f"{provider.ewma_latency_ms:.1f} ms",
                f"{provider.cooldown_remaining_seconds:.1f}s",
                provider.last_error or "-",
            )
    else:
        cb_table.add_row("-", "-", "-", "-", "-", "0 / 0", "0", "0.0 ms", "0.0s", "no providers")
    console.print(cb_table)

    cache = overview.cache
    cache_table = Table(title="Cache Telemetry", box=box.ROUNDED, header_style="bold cyan")
    cache_table.add_column("Enabled")
    cache_table.add_column("Exact Entries", justify="right")
    cache_table.add_column("Semantic Entries", justify="right")
    cache_table.add_column("Exact Hits", justify="right")
    cache_table.add_column("Semantic Hits", justify="right")
    cache_table.add_column("Misses", justify="right")
    cache_table.add_column("Bypasses", justify="right")
    cache_table.add_column("Evictions", justify="right")
    cache_table.add_column("Hit Rate", justify="right")
    cache_table.add_row(
        "yes" if cache.enabled else "no",
        f"{cache.exact_entries:,}",
        f"{cache.semantic_entries:,}",
        f"{cache.exact_hits:,}",
        f"{cache.semantic_hits:,}",
        f"{cache.misses:,}",
        f"{cache.bypasses:,}",
        f"{cache.evictions:,}",
        f"{cache.hit_rate:.1%}",
    )
    console.print(cache_table)

    tenants_table = Table(title="Tenant Usage & Cost", box=box.ROUNDED, header_style="bold green")
    tenants_table.add_column("Tenant", style="bold", no_wrap=True)
    tenants_table.add_column("Requests", justify="right")
    tenants_table.add_column("Errors", justify="right")
    tenants_table.add_column("Cache Hits", justify="right")
    tenants_table.add_column("Prompt Tokens", justify="right")
    tenants_table.add_column("Completion Tokens", justify="right")
    tenants_table.add_column("Est. Cost (USD)", justify="right")
    if overview.tenants:
        for tenant in overview.tenants:
            tenants_table.add_row(
                tenant.tenant,
                f"{tenant.requests:,}",
                f"{tenant.errors:,}",
                f"{tenant.cache_hits:,}",
                f"{tenant.prompt_tokens:,}",
                f"{tenant.completion_tokens:,}",
                f"${tenant.estimated_cost_usd:.6f}",
            )
    else:
        tenants_table.add_row("(no tenant traffic yet)", "0", "0", "0", "0", "0", "$0.000000")
    console.print(tenants_table)


@app.command()
def serve(
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="Path to YAML/JSON gateway config file. Uses default GatewayConfig if omitted.",
        ),
    ] = None,
    env_file: Annotated[
        Path | None,
        typer.Option(
            "--env-file",
            help="Optional .env file to load before starting (existing process env vars win).",
        ),
    ] = None,
    host: Annotated[
        str | None,
        typer.Option("--host", help="Override server bind host."),
    ] = None,
    port: Annotated[
        int | None,
        typer.Option("--port", min=1, max=65535, help="Override server listening port."),
    ] = None,
    no_cache: Annotated[
        bool,
        typer.Option("--no-cache", help="Disable exact and semantic caching."),
    ] = False,
    strategy: Annotated[
        str | None,
        typer.Option(
            "--strategy",
            help=(
                "Override routing strategy "
                "(priority_failover, weighted_round_robin, least_latency)."
            ),
        ),
    ] = None,
) -> None:
    """Start the llmGateWay HTTP server with uvicorn."""
    console = _make_console()

    if strategy is not None and strategy not in VALID_ROUTING_STRATEGIES:
        allowed = ", ".join(VALID_ROUTING_STRATEGIES)
        console.print(
            f"[bold red]Invalid --strategy '{strategy}'.[/bold red] Choose one of: {allowed}"
        )
        raise typer.Exit(code=1)

    _load_cli_env(env_file, config_path=config, console=console)

    if config is not None:
        try:
            cfg = load_gateway_config(config, auto_load_env=False)
        except Exception as exc:
            console.print(f"[bold red]Failed to load config '{config}':[/bold red] {exc}")
            raise typer.Exit(code=1) from exc
        config_source = str(config)
    else:
        cfg = GatewayConfig()
        config_source = "default (in-memory GatewayConfig)"

    if host is not None:
        cfg.server.host = host
    if port is not None:
        cfg.server.port = port
    if no_cache:
        cfg.cache.enabled = False
    if strategy is not None:
        cfg.routing.strategy = cast(RoutingStrategy, strategy)

    render_startup_banner(cfg, config_source=config_source, console=console)
    gateway_app = _create_gateway_app(cfg)
    uvicorn.run(gateway_app, host=cfg.server.host, port=cfg.server.port)


@app.command()
def validate(
    config_path: Annotated[
        Path,
        typer.Argument(help="Path to YAML or JSON gateway configuration file."),
    ],
    env_file: Annotated[
        Path | None,
        typer.Option(
            "--env-file",
            help="Optional .env file to load before validating (existing process env vars win).",
        ),
    ] = None,
) -> None:
    """Validate a gateway YAML/JSON config file and print a summary table."""
    console = _make_console()
    _load_cli_env(env_file, config_path=config_path, console=console)
    try:
        cfg = load_gateway_config(config_path, auto_load_env=False)
    except Exception as exc:
        console.print(
            Panel(
                f"[bold red]INVALID[/bold red]: {config_path}\n{exc}",
                title="Configuration Validation Failed",
                border_style="red",
            )
        )
        raise typer.Exit(code=1) from exc

    render_config_summary(cfg, config_path=config_path, console=console)


@app.command()
def configs(
    config_dir: Annotated[
        Path,
        typer.Option(
            "--dir",
            "-d",
            help="Directory containing YAML gateway config files.",
        ),
    ] = Path("configs"),
) -> None:
    """List all YAML configs in a directory and show VALID/INVALID status."""
    console = _make_console()
    load_default_env_files(override=False)
    if not config_dir.exists() or not config_dir.is_dir():
        console.print(f"[bold red]Config directory not found:[/bold red] {config_dir}")
        raise typer.Exit(code=1)

    yaml_files = sorted(
        p for p in config_dir.iterdir() if p.is_file() and p.suffix.lower() in {".yaml", ".yml"}
    )

    table = Table(
        title=f"Gateway Configs ({config_dir})",
        box=box.ROUNDED,
        header_style="bold cyan",
    )
    table.add_column("File", style="bold", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Providers", justify="right", no_wrap=True)
    table.add_column("Strategy", no_wrap=True)
    table.add_column("Cache", no_wrap=True)
    table.add_column("Gateway / Details")

    if not yaml_files:
        console.print(f"[yellow]No YAML config files found in {config_dir}[/yellow]")
        return

    for file_path in yaml_files:
        try:
            cfg = load_gateway_config(file_path, auto_load_env=False)
        except Exception as exc:
            first_line = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            table.add_row(
                file_path.name,
                Text("INVALID", style="bold red"),
                "-",
                "-",
                "-",
                first_line[:90],
            )
        else:
            enabled_count = sum(1 for p in cfg.providers if p.enabled)
            cache_label = (
                "exact+semantic"
                if cfg.cache.enabled and cfg.cache.semantic_enabled
                else ("exact" if cfg.cache.enabled else "off")
            )
            pii_state = "on" if cfg.guardrails.pii_redaction_enabled else "off"
            table.add_row(
                file_path.name,
                Text("VALID", style="bold green"),
                f"{enabled_count}/{len(cfg.providers)}",
                cfg.routing.strategy,
                cache_label,
                f"{cfg.name} (port={cfg.server.port}, pii={pii_state})",
            )

    console.print(table)


@app.command()
def health(
    url: Annotated[
        str,
        typer.Option("--url", "-u", help="Gateway base URL."),
    ] = "http://127.0.0.1:9000",
    timeout: Annotated[
        float,
        typer.Option("--timeout", "-t", min=0.1, help="HTTP request timeout in seconds."),
    ] = 5.0,
) -> None:
    """Probe /api/health and print a Rich readiness table."""
    console = _make_console()
    endpoint = f"{url.rstrip('/')}/api/health"
    started = time.perf_counter()

    try:
        with _build_http_client(timeout=timeout) as client:
            response = client.get(endpoint)
    except httpx.HTTPError as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        table = Table(title="Gateway Health Probe", box=box.ROUNDED, header_style="bold red")
        table.add_column("Field", style="bold")
        table.add_column("Value")
        table.add_row("Endpoint", endpoint)
        table.add_row("Readiness", "[bold red]UNREACHABLE[/bold red]")
        table.add_row("Elapsed", f"{elapsed_ms:.1f} ms")
        table.add_row("Error", str(exc))
        console.print(table)
        raise typer.Exit(code=1) from exc

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    try:
        payload: Any = response.json()
    except ValueError as exc:
        console.print(
            f"[bold red]Invalid JSON from {endpoint} (HTTP {response.status_code}):[/bold red] "
            f"{exc}"
        )
        raise typer.Exit(code=1) from exc

    reported_status = (
        str(payload.get("status", "ok" if response.is_success else "error"))
        if isinstance(payload, dict)
        else ("ok" if response.is_success else "error")
    )
    is_healthy = response.is_success and reported_status.lower() in HEALTHY_STATUS_VALUES

    table = Table(
        title="Gateway Readiness",
        box=box.ROUNDED,
        header_style="bold green" if is_healthy else "bold red",
    )
    table.add_column("Check", style="bold")
    table.add_column("Value")
    table.add_row("Endpoint", endpoint)
    table.add_row(
        "Readiness",
        "[bold green]HEALTHY[/bold green]" if is_healthy else "[bold red]UNHEALTHY[/bold red]",
    )
    table.add_row("HTTP Status", str(response.status_code))
    table.add_row("Reported Status", reported_status)
    table.add_row("Probe Latency", f"{elapsed_ms:.1f} ms")

    if isinstance(payload, dict):
        for key, value in payload.items():
            if key == "status":
                continue
            if isinstance(value, list):
                rendered = f"{len(value)} item(s)"
            elif isinstance(value, dict):
                rendered = ", ".join(f"{k}={v}" for k, v in value.items())
            else:
                rendered = str(value)
            table.add_row(str(key), rendered)

    console.print(table)
    if not is_healthy:
        raise typer.Exit(code=1)


@app.command()
def stats(
    url: Annotated[
        str,
        typer.Option("--url", "-u", help="Gateway base URL."),
    ] = "http://127.0.0.1:9000",
    admin_key: Annotated[
        str | None,
        typer.Option(
            "--admin-key",
            envvar="LLMGATEWAY_ADMIN_KEY",
            help="Optional admin API key for /admin/overview.",
        ),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option("--timeout", "-t", min=0.1, help="HTTP request timeout in seconds."),
    ] = 5.0,
) -> None:
    """Fetch /admin/overview and display KPI, Circuit Breaker, Cache, and Tenant tables."""
    console = _make_console()
    endpoint = f"{url.rstrip('/')}/admin/overview"
    headers: dict[str, str] = {}
    if admin_key and admin_key.strip():
        token = admin_key.strip()
        headers["Authorization"] = f"Bearer {token}"
        headers["X-Admin-Key"] = token

    try:
        with _build_http_client(timeout=timeout) as client:
            response = client.get(endpoint, headers=headers)
    except httpx.HTTPError as exc:
        console.print(
            Panel(
                f"[bold red]Unable to reach {endpoint}[/bold red]\n{exc}",
                title="Gateway Stats Error",
                border_style="red",
            )
        )
        raise typer.Exit(code=1) from exc

    if not response.is_success:
        detail = response.text.strip()[:200]
        console.print(
            Panel(
                f"[bold red]HTTP {response.status_code}[/bold red] from {endpoint}\n{detail}",
                title="Gateway Stats Request Failed",
                border_style="red",
            )
        )
        raise typer.Exit(code=1)

    try:
        payload = response.json()
        overview = GatewayOverviewSnapshot.model_validate(payload)
    except (ValueError, ValidationError) as exc:
        console.print(
            Panel(
                f"[bold red]Invalid overview payload from {endpoint}[/bold red]\n{exc}",
                title="Gateway Stats Parse Error",
                border_style="red",
            )
        )
        raise typer.Exit(code=1) from exc

    render_overview_tables(overview, url=url.rstrip("/"), console=console)


if __name__ == "__main__":
    app()
