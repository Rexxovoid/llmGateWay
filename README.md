# llmGateWay

[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776ab.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688.svg)](https://fastapi.tiangolo.com/)
[![Tests](https://img.shields.io/badge/pytest-139%20passed-2ea44f.svg)](tests/)
[![Ruff](https://img.shields.io/badge/ruff-0%20errors-261230.svg)](pyproject.toml)

**企业级 OpenAI / DeepSeek 兼容 AI 网关（AI Gateway）**——面向多租户 Agent 生产流量的统一模型接入、智能路由、熔断容灾、双令牌桶限流、两级语义缓存、安全护栏与全链路可观测性控制平面。

作为 **AI 客服工程三部曲** 的底层基础设施核心，本仓库与上游业务系统 [**OrderAgent**](https://github.com/Rexxovoid/customer-service-AgentV1) 以及全链路压测平台 [**agentStress**](https://github.com/Rexxovoid/agentStress) 原生打通，形成 **「业务 Agent → AI 网关 → 压测验收」** 完整闭环。

---

## 核心特性

- **双路径 OpenAI / DeepSeek 协议兼容**：同时提供 `POST /v1/chat/completions` 与 `POST /chat/completions`，完整透传 `tools`、`tool_choice`、`response_format`、`stream_options` 及 DeepSeek `thinking` / `extra_body` 扩展参数，LangChain `ChatDeepSeek` 与 OpenAI SDK 零改造直连。
- **多策略路由与三态熔断器**：支持 `priority_failover`（优先级主备）、`weighted_round_robin`（Nginx 平滑加权轮询）与 `least_latency`（EWMA 最低延迟）；单 Provider 三态熔断器（`closed → open → half_open → closed`）结合 **SSE 首块缓冲前透明切换（First-Chunk Failover）**，实现上游 60% 故障率下客户端 **0.00% 报错**。
- **两级混合缓存（Exact + Semantic）**：
  - **Tier 1 精确缓存**：规范化消息、工具与模型别名后的 SHA-256 哈希 + LRU + TTL。
  - **Tier 2 轻量双语语义缓存**：零外部 Embedding 依赖，基于中英文 2-gram TF 余弦相似度，严格按 `(model, system_prompt_hash)` 隔离，并内置**热安全关键词防误击保护**（`发烫 / 鼓包 / 焦味 / 冒烟 / 起火 / 漏液 / 进水`）。
  - **流式缓存 SSE 协议回放**：缓存命中 `stream=true` 请求时以标准 OpenAI SSE 帧回放并保持 `usage` 字段一致。
- **多租户鉴权、双令牌桶限流与预算守卫**：虚拟 API Key 鉴权、模型白名单、原子级 **RPM + TPM 双令牌桶**、24 小时 USD 预算上限及响应后 Token 精确对账。
- **输入安全护栏（Guardrails）**：中英文 PII 自动脱敏（手机号/座机/身份证/邮箱/微信号/QQ 号/`Bearer`/`sk-*` 凭据，规避订单号误伤）、中英文 Prompt Injection 检测（`off / tag / block`）、最大输入字符与 `max_tokens` 硬顶保护。
- **企业级可观测性与零 CDN 控制面板**：
  - SQLite WAL 持久化成本账本与按租户费用归因；
  - Prometheus Text 0.0.4 `/metrics` 指标（请求数、延迟直方图、TTFT 直方图、分层缓存命中、Token 与成本、熔断器状态）；
  - 原子落盘脱敏请求追踪日志 `<log_dir>/gateway/{request_id}.json`（严禁落盘明文 Prompt / 密钥）；
  - 内置暗黑运维控制台 `/dashboard`（实时 KPI、熔断器一键 `Trip/Reset`、缓存一键 `Clear`、租户用量表、最近请求追踪）。
- **零成本高保真离线联调引擎（`MockEchoProvider`）**：支持 OpenAI `tool_calls`、结构化 `json_object`、热安全告警、可配置 TTFT/抖动与 502/429 故障注入，断网即可完整跑通三项目联调与混沌压测。

---

## 系统架构

```mermaid
flowchart LR
    AS["agentStress<br/>(压测与 SLO 诊断平台)"] -->|业务流量 / 混沌压测| OA["OrderAgent<br/>(DeepAgents + LangGraph 售后客服)"]
    AS -->|直连 SSE / 缓存 A/B / 故障压测| GW
    OA -->|ChatDeepSeek OpenAI 协议<br/>Bearer Virtual Key| GW

    subgraph GW["llmGateWay (FastAPI Data Plane + Admin Plane)"]
        direction TB
        P1["1. 虚拟 Key 鉴权 & 模型白名单"]
        P2["2. 并发保护 & 双令牌桶 RPM/TPM/预算"]
        P3["3. 安全护栏 (PII 脱敏 / 注入拦截)"]
        P4["4. 两级缓存 (Exact SHA-256 + Semantic TF)"]
        P5["5. 多策略路由 + 三态熔断 + SSE 首块切换"]
        P6["6. SQLite WAL 账本 / Prometheus / 脱敏日志 / Dashboard"]
        P1 --> P2 --> P3 --> P4 --> P5 --> P6
    end

    P5 -->|Primary| UP1["DeepSeek / OpenAI / vLLM<br/>(或 MockEchoProvider)"]
    P5 -->|Fallback| UP2["Qwen / Backup Provider<br/>(或 MockHealthyBackup)"]
```

---

## 30 秒快速上手

### 1. 安装依赖（推荐使用 `uv`）

```bash
git clone https://github.com/Rexxovoid/llmGateWay.git
cd llmGateWay
uv sync --extra dev
```

### 2. 启动本地零成本 Mock 网关

```bash
uv run llmgateway serve --config configs/gateway_local_mock.yaml
```

打开浏览器访问：
- 实时控制面板：`http://127.0.0.1:9000/dashboard`
- 健康检查：`http://127.0.0.1:9000/api/health`
- Prometheus 指标：`http://127.0.0.1:9000/metrics`

### 3. 发送标准 OpenAI 协议请求

```bash
curl -s http://127.0.0.1:9000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "deepseek-chat",
    "temperature": 0.0,
    "messages": [{"role": "user", "content": "我这蓝牙耳机左耳突然没声音了咋办"}]
  }'
```

### 4. CLI 运维命令

```bash
uv run llmgateway configs                      # 列出并校验 configs/ 下所有配置
uv run llmgateway validate configs/gateway_orderagent_deepseek.yaml
uv run llmgateway health --url http://127.0.0.1:9000
uv run llmgateway stats  --url http://127.0.0.1:9000
```

### 5. Docker 单服务一键运行

```bash
docker compose up --build
```

### 6. 三项目一体化一键联调（Docker & 本机纯 HTTP 直连，免配置 HTTPS）

通过 `deploy/trilogy/` 可一键联动 `llmGateWay (:9000)` + `OrderAgent (:8000)` + `agentStress`：

```powershell
# 1) 初始化本地环境文件（可选静默同步上游密钥，零明文回显，受 .gitignore 保护）
.\deploy\trilogy\trilogy.ps1 -Action init-env

# 2) 模式一：Docker Compose 一键启动（默认零成本 Mock；切换真云端用 -Profile live）
.\deploy\trilogy\trilogy.ps1 -Mode docker -Profile mock -Action up
.\deploy\trilogy\trilogy.ps1 -Mode docker -Profile mock -Action smoke -WithStress

# 3) 模式二：本机纯 HTTP 直连启动（无需 Docker，自动隔离 Mock 库与日志）
.\deploy\trilogy\trilogy.ps1 -Mode local -Profile mock -Action up
.\deploy\trilogy\trilogy.ps1 -Mode local -Profile mock -Action smoke -WithStress
.\deploy\trilogy\trilogy.ps1 -Mode local -Action down
```

详见 [三项目一键部署快速手册 (`deploy/trilogy/README.md`)](deploy/trilogy/README.md) 与 [跨三项目问题复盘与一体化部署指南 (`docs/TRILOGY_ONECLICK_INTEGRATION_GUIDE.md`)](docs/TRILOGY_ONECLICK_INTEGRATION_GUIDE.md)。

---

## 实测验证结果（100% 真实本机联调采集）

- **单元测试 & 静态检查**：`uv run ruff check src tests` **0 errors**，`uv run pytest -q` **139 passed (0 warnings)**。
- **Benchmark A（`agentStress → llmGateWay` 缓存 OFF vs ON A/B 对比，144 路 SSE 请求）**：
  - P50 延迟：`49.24 ms → 4.36 ms`（**-91.15%**）
  - P95 延迟：`50.39 ms → 5.39 ms`（**-89.31%**）
  - TTFT P95：`48.90 ms → 4.82 ms`（**-90.14%**）
  - 平均流式吞吐：`1,875.87 tok/s → 18,957.95 tok/s`（**+910.62%**）
  - 缓存命中率：`97.2%`（117 精确命中 + 23 语义命中），估算成本下降 **-97.45%**（`$0.013922` → `$0.000355`）
- **Benchmark B（`agentStress → llmGateWay` 混沌故障压测，主后端 60% 502 注入）**：
  - 128 路实时 SSE 请求实现 **0.00% 客户端错误率**（SLO 全绿）；
  - 主后端连续失败后自动熔断为 `OPEN`，5 次首块透明故障切换至健康备节点，P95 延迟仅 `19.06 ms`。
- **Benchmark C（全链路三项目闭环：`agentStress → OrderAgent → llmGateWay`）**：
  - OrderAgent 侧：596 请求、**0.00% 意外错误率**、49.16 RPS、P95 `151.61 ms`、4/4 SLO 全绿、100% 白盒日志关联、0 跨用户泄漏；
  - llmGateWay 侧：承接 263 次真实 `ChatDeepSeek` 调用、**0 报错**、网关 P50 **`0.58 ms`**、缓存命中率 `66.2%`（174 次精确命中）、完整记录 630,801 Token 与 263 份脱敏追踪日志。

- **Benchmark D1–D3（全真在线 RAGFlow + 真云端 DeepSeek / Qwen 生产链路联调）**：
  - **D1（全真闭环）**：`OrderAgent` 接入在线 RAGFlow（`rag_mode=remote`）+ `llmGateWay` 接入云端 DeepSeek，91 业务请求 **`0.00%` 意外报错**、4/4 SLO 全绿、100% 白盒拆解真实 RAG 耗时（`binding P50=0.01ms` / `retrieval P50=597.93ms` / `selection P50=609.18ms`）；
  - **D2（真云端熔断切换）**：手动熔断 `deepseek-primary` 置 `OPEN` 后，`OrderAgent + RAGFlow` 无感切至阿里云 **`qwen3.8-flash`**（`1,561.7ms`, HTTP 200），精准输出状态机澄清问句；
  - **D3（真云端 DeepSeek 缓存 A/B）**：P50 延迟 `922.78ms → 5.58ms`（**-99.40%**），P95 `-99.30%`，吞吐 `1.92 → 19.30 RPS`（**+907.47%**），命中率 `97.9%`，单请求云端费用下降 **-97.92%**。

---

## 目录结构

```text
llmGateWay/
├── configs/
│   ├── gateway_local_mock.yaml          # 本地零成本 Mock（含两级缓存与 PII 护栏）
│   ├── gateway_orderagent_deepseek.yaml # 生产级 DeepSeek 主 + Qwen 备配置模板
│   ├── gateway_chaos_failover.yaml      # 60% 主后端故障注入混沌容灾演示配置
│   └── gateway_tri_project_demo.yaml    # 三项目联调专用配置
├── deploy/trilogy/
│   ├── compose.trilogy.yaml             # 三项目统一 Docker Compose 编排（trilogy-net 纯 HTTP）
│   ├── trilogy.ps1                      # Windows PS 5.1 一键启停/冒烟/压测编排脚本
│   ├── .env.trilogy.example             # 三项目零密钥环境模板
│   └── README.md                        # Docker 与本机直连快速上手手册
├── docs/
│   ├── TRILOGY_ONECLICK_INTEGRATION_GUIDE.md # 跨三项目问题复盘、方案与双模式部署完整指南
│   ├── DESIGN_AND_GUIDE.md              # 详细架构设计、实测数据、Bug 复盘与使用指南
│   └── TRILOGY_FINAL_REPORT.md          # 三项目全链路综合项目报表（OrderAgent + agentStress + llmGateWay）
├── src/llmgateway/
│   ├── app.py                           # FastAPI 数据面、控制面与异步 SSE 管线
│   ├── cli.py                           # Rich + Typer CLI（serve/validate/configs/health/stats）
│   ├── config.py / models.py            # Pydantic v2 配置与 OpenAI 协议契约
│   ├── cache/two_tier_cache.py          # Tier 1 SHA-256 + Tier 2 双语语义缓存
│   ├── guardrails/security.py           # PII 脱敏 + Prompt Injection 防护
│   ├── observability/{ledger,metrics}.py# SQLite WAL 账本 + Prometheus + 脱敏日志
│   ├── providers/{base,openai_compat,mock_echo,registry}.py
│   ├── resilience/{circuit_breaker,rate_limiter}.py
│   ├── routing/router.py                # 多策略路由器与 EWMA 延迟追踪
│   └── static/dashboard.html            # 零 CDN 自包含暗黑运维控制台
├── tests/                               # 139 项单元测试与全栈 E2E 测试
├── .env.example / Dockerfile / compose.yaml / .github/workflows/ci.yml
└── pyproject.toml
```

---

## 延伸文档与完整团队报表

- [**三项目 Docker 与本机纯 HTTP 一键联调问题复盘与部署指南 (`docs/TRILOGY_ONECLICK_INTEGRATION_GUIDE.md`)**](docs/TRILOGY_ONECLICK_INTEGRATION_GUIDE.md)
- [**三项目一键编排快速上手 (`deploy/trilogy/README.md`)**](deploy/trilogy/README.md)
- [设计思路、测试结果、Bug 复盘与完整使用指南 (`docs/DESIGN_AND_GUIDE.md`)](docs/DESIGN_AND_GUIDE.md)
- [三项目联动全景综合报表 (`docs/TRILOGY_FINAL_REPORT.md`)](docs/TRILOGY_FINAL_REPORT.md)
- **专家团队 5 卷分册详细总报表 (`docs/team_report/`)**：
  - [00 — 团队交付总报表与核心战报 (`00_EXECUTIVE_SUMMARY.md`)](docs/team_report/00_EXECUTIVE_SUMMARY.md)
  - [01 — 三大项目功能矩阵与架构设计思路 (`01_SYSTEM_ARCHITECTURE_AND_LOGIC.md`)](docs/team_report/01_SYSTEM_ARCHITECTURE_AND_LOGIC.md)
  - [02 — 6 组全链路实测与在线 RAGFlow/DeepSeek/Qwen 报表 (`02_TRI_PROJECT_LIVE_TEST_REPORT.md`)](docs/team_report/02_TRI_PROJECT_LIVE_TEST_REPORT.md)
  - [03 — 跨三项目 14 个真实 Bug 狩猎与复盘手册 (`03_BUGS_AND_SOLUTIONS_POSTMORTEM.md`)](docs/team_report/03_BUGS_AND_SOLUTIONS_POSTMORTEM.md)
  - [04 — 三项目运维手册与现场演示剧本 (`04_OPERATIONS_AND_DEMO_PLAYBOOK.md`)](docs/team_report/04_OPERATIONS_AND_DEMO_PLAYBOOK.md)
