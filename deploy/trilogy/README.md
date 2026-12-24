# Tri-Project One-Click Deployment & Local Direct-Connect Guide

> **Stack**: `llmGateWay` (`:9000`) + `OrderAgent` (`:8000`) + `agentStress` (on-demand stress runner)
> **Network**: Plain HTTP inside Docker (`http://llmgateway:9000/v1`, `http://orderagent:8000`) and on local loopback (`http://127.0.0.1:9000/v1`, `http://127.0.0.1:8000`). **No HTTPS certificates or reverse proxy setup required.**

---

## 1. Repository Layout

The compose file and helper script assume the standard sibling layout on disk (customizable via `ORDERAGENT_DIR` and `AGENTSTRESS_DIR` in `.env.trilogy`):

```text
E:\
├── llmGateWay\                     # Gateway (:9000) — contains deploy/trilogy/
│   └── deploy\trilogy\
│       ├── compose.trilogy.yaml    # Unified Docker Compose stack
│       ├── .env.trilogy.example    # Zero-secret environment template
│       ├── trilogy.ps1             # Windows PowerShell 5.1+ one-click helper
│       └── README.md               # This guide
├── orderagent\                     # OrderAgent Web + Agent (:8000)
└── fightProfile\agentStress\       # Load & latency-decomposition test suite
```

---

## 2. First-Time Environment Setup (Zero-Secret Safe)

Generate the gitignored `deploy/trilogy/.env.trilogy` from `.env.trilogy.example`:

```powershell
cd e:\llmGateWay
.\deploy\trilogy\trilogy.ps1 -Action init-env
```

- If `e:\orderagent\.env` exists, `-Action init-env` automatically copies `DEEP_API_KEY`, `QIWEN_API_KEY`, `RAGFLOW_*`, and `LANGFUSE_*` into `deploy/trilogy/.env.trilogy` **without ever printing secret values to the console**.
- Pass `-NoSync` to create a clean blank template without reading `e:\orderagent\.env`, or `-Force` to overwrite an existing `.env.trilogy`.
- `deploy/trilogy/.gitignore` ensures `.env.trilogy` is never tracked or committed to Git.

---

## 3. Mode A — Docker Compose One-Click Stack (Recommended)

> Prerequisite: **Docker Desktop for Windows** is running (Linux container engine ready).

### 3.1 Zero-Cost Mock Mode (No Cloud API Keys Needed)

```powershell
cd e:\llmGateWay

# Start llmGateWay (:9000, mock providers) + OrderAgent (:8000 -> http://llmgateway:9000/v1)
.\deploy\trilogy\trilogy.ps1 -Mode docker -Profile mock -Action up

# Verify health, catalog, and end-to-end /v1/chat/completions
.\deploy\trilogy\trilogy.ps1 -Mode docker -Profile mock -Action smoke

# Also run agentStress inside Docker against http://orderagent:8000
.\deploy\trilogy\trilogy.ps1 -Mode docker -Profile mock -Action smoke -WithStress

# Inspect status or logs
.\deploy\trilogy\trilogy.ps1 -Mode docker -Action status
.\deploy\trilogy\trilogy.ps1 -Mode docker -Action logs -Tail 80

# Stop and clean up containers
.\deploy\trilogy\trilogy.ps1 -Mode docker -Action down
```

### 3.2 Live Cloud Mode (Real DeepSeek Primary + Qwen Backup)

Ensure `DEEP_API_KEY` (and optionally `QIWEN_API_KEY`, `RAGFLOW_*`) are populated in `deploy/trilogy/.env.trilogy` via `-Action init-env`, then run:

```powershell
.\deploy\trilogy\trilogy.ps1 -Mode docker -Profile live -Action up
.\deploy\trilogy\trilogy.ps1 -Mode docker -Profile live -Action smoke
```

### 3.3 Direct `docker compose` Commands (Optional)

You can also invoke Docker Compose directly:

```powershell
cd e:\llmGateWay

# Start core services (llmgateway + orderagent)
docker compose -f deploy/trilogy/compose.trilogy.yaml --env-file deploy/trilogy/.env.trilogy up --build -d

# Run agentStress against OrderAgent over trilogy-net
docker compose -f deploy/trilogy/compose.trilogy.yaml --env-file deploy/trilogy/.env.trilogy --profile stress run --rm agentstress run presets/trilogy_docker_smoke.yaml --fail-on-slo --no-progress

# Run agentStress directly against llmGateWay SSE stream over trilogy-net
docker compose -f deploy/trilogy/compose.trilogy.yaml --env-file deploy/trilogy/.env.trilogy --profile stress run --rm agentstress run presets/trilogy_gateway_direct.yaml --url http://llmgateway:9000 --fail-on-slo --no-progress

# Initialize OrderAgent demo accounts inside the Docker volume (for interactive Mall login)
docker compose -f deploy/trilogy/compose.trilogy.yaml exec orderagent orderagent-accounts init --apply

# Tear down
docker compose -f deploy/trilogy/compose.trilogy.yaml --profile stress down
```

Stress reports written by the `agentstress` container are persisted on the host at `e:\llmGateWay\runtime\trilogy\reports\`.

---

## 4. Mode B — Local Dev Plain-HTTP Direct Connect (No Docker Required)

> Prerequisite: Python 3.12+ and `uv` installed on Windows.

```powershell
cd e:\llmGateWay

# 1. Start llmGateWay (127.0.0.1:9000) and OrderAgent (127.0.0.1:8000 -> http://127.0.0.1:9000/v1)
.\deploy\trilogy\trilogy.ps1 -Mode local -Profile mock -Action up

# 2. Check process & HTTP health status
.\deploy\trilogy\trilogy.ps1 -Mode local -Action status

# 3. Run smoke verification (add -WithStress to also run agentStress presets/trilogy_local_smoke.yaml)
.\deploy\trilogy\trilogy.ps1 -Mode local -Profile mock -Action smoke -WithStress

# 4. Run gateway direct SSE stress preset
.\deploy\trilogy\trilogy.ps1 -Mode local -Profile mock -Action smoke -WithStress -StressPreset presets/trilogy_gateway_direct.yaml

# 5. View detached service logs (saved under runtime/trilogy/logs/)
.\deploy\trilogy\trilogy.ps1 -Mode local -Action logs -Tail 60

# 6. Cleanly terminate both service process trees and free ports 9000 & 8000
.\deploy\trilogy\trilogy.ps1 -Mode local -Action down
```

- **Mock-mode DB & `.env` isolation**: In `-Mode local -Profile mock`, `trilogy.ps1` automatically sets `ORDERAGENT_ENV_FILE=none` and points OrderAgent's `AFTER_SALES_DB_PATH` / `EVOLUTION_DB_PATH` (and derived chat/log directories) to `e:\llmGateWay\runtime\trilogy\orderagent_mock\` (unless you explicitly set those env vars yourself), keeping `e:\orderagent\runtime\` and any remote RAGFlow/Langfuse configuration completely untouched.
- **Live local mode**: Switch `-Profile mock` to `-Profile live` after running `-Action init-env`:
  ```powershell
  .\deploy\trilogy\trilogy.ps1 -Mode local -Profile live -Action up
  ```

---

## 5. Service Endpoints Reference

| Service | Endpoint | Purpose |
| :--- | :--- | :--- |
| **llmGateWay** | `http://127.0.0.1:9000/dashboard` | Real-time KPI, circuit breaker, cache & tenant cost dashboard |
| **llmGateWay** | `http://127.0.0.1:9000/api/health` | Gateway readiness probe (`200 ok` / `503 degraded`) |
| **llmGateWay** | `http://127.0.0.1:9000/metrics` | Prometheus text metrics |
| **llmGateWay** | `http://127.0.0.1:9000/v1/chat/completions` | OpenAI / DeepSeek-compatible Chat API |
| **OrderAgent** | `http://127.0.0.1:8000/` | OrderAgent Mall & Customer Service Web UI |
| **OrderAgent** | `http://127.0.0.1:8000/api/health` | OrderAgent readiness probe (`storage`, `catalog_loaded`, `model_configured`, `rag_mode`) |
| **OrderAgent** | `http://127.0.0.1:8000/api/catalog` | Product catalog JSON endpoint |

---

## 6. Troubleshooting

- **Docker Desktop not running**: `trilogy.ps1 -Mode docker -Action up` detects this cleanly via `docker info` and shows exact instructions to either start Docker Desktop or switch immediately to `-Mode local`.
- **Port conflict (`9000` or `8000` already in use)**: Stop previous services with `.\deploy\trilogy\trilogy.ps1 -Mode local -Action down`, or pass custom ports via `-GatewayPort 9010 -OrderAgentPort 8010`.
- **Interactive Mall login demo accounts**: If you want to log into `http://127.0.0.1:8000/` in a browser, run once in `e:\orderagent`:
  ```powershell
  cd e:\orderagent
  uv run orderagent-accounts init --apply
  ```
  Demo credentials are written locally to `e:\orderagent\runtime\auth\demo_credentials.json`.
