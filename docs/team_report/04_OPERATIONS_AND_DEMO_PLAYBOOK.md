# 04 — 三项目部署运维手册与现场联调演示剧本

> 本文档提供三项目（`OrderAgent` + `llmGateWay` + `agentStress`）从零启动、切换在线 RAGFlow/DeepSeek/Qwen 生产模式、使用实时控制台与 Prometheus、以及 **3 分钟 / 10 分钟面试与答辩演示** 的全套实操命令。

---

## 1. 环境前置与安全规范

- **运行环境**：Python `3.12+`、`uv` 包管理器（或 Docker Desktop）。
- **凭据安全红线**：
  - 所有真实 API Key（`DEEP_API_KEY`、`QIWEN_API_KEY`、`RAGFLOW_API_KEY`、`LLMGATEWAY_ADMIN_KEY` 等）**严禁硬编码到代码或 YAML**，统一通过环境变量或未追踪的本地 `.env` 注入；
  - 压测或演示时请使用独立临时数据库目录，避免向生产 SQLite 库或线上 RAGFlow 知识库写入脏数据。

---

## 2. 场景一：30 秒零成本离线三项目启动（无需任何 API Key）

### 步骤 1：启动 `llmGateWay`（端口 9000，内置 Mock + 缓存 + 控制台）
```powershell
cd e:\llmGateWay
uv sync --extra dev
uv run llmgateway serve --config configs/gateway_local_mock.yaml
```
浏览器打开实时控制面板：`http://127.0.0.1:9000/dashboard`

### 步骤 2：CLI 实时巡检与运维指令
```powershell
uv run llmgateway configs                                # 校验全部 YAML 配置
uv run llmgateway health --url http://127.0.0.1:9000     # 健康探针
uv run llmgateway stats  --url http://127.0.0.1:9000     # Rich 终端实时报表
```

### 步骤 3：用 `agentStress` 跑通混沌熔断压测（60% 主后端故障 → 0% 报错）
```powershell
# 终端 A：启动混沌故障配置（端口 8099）
cd e:\llmGateWay
uv run llmgateway serve --config configs/gateway_chaos_failover.yaml --port 8099

# 终端 B：发起 SSE 流式压测并执行 SLO 自动化门禁
cd e:\fightProfile\agentStress
uv run agentstress run presets/llm_gateway_stream.yaml --fail-on-slo
```

---

## 3. 场景二：生产模式联调（连接真实在线 RAGFlow + DeepSeek 主 + Qwen 备）

### 步骤 1：在 PowerShell 注入环境变量并启动生产配置 `llmGateWay`
```powershell
$env:DEEP_API_KEY = "<your-deepseek-api-key>"
$env:QIWEN_API_KEY = "<your-dashscope-qwen-api-key>"
$env:ORDERAGENT_GATEWAY_KEY = "gw-orderagent-prod"
$env:LLM_GATEWAY_API_KEY = "gw-agentstress-prod"
$env:LLMGATEWAY_ADMIN_KEY = "gw-admin-secret"

cd e:\llmGateWay
uv run llmgateway validate configs/gateway_orderagent_deepseek.yaml
uv run llmgateway serve --config configs/gateway_orderagent_deepseek.yaml --port 9000
```

> 提示：也可将上述变量写入本机未追踪的 `.env`（参考 `.env.example`），CLI 会自动加载且保留已有进程环境变量优先级，或通过 `--env-file` 指定文件。`configs/gateway_orderagent_deepseek.yaml` 已原生支持 `deepseek-v4-flash` / `qwen3.8-flash` 以及历史模型名 `orderagent-default` / `deepseek-chat` / `deepseek-reasoner` / `qwen-plus`。

### 步骤 2：将 `OrderAgent` 接入 `llmGateWay`
- **生产部署（HTTPS 反代后）**：直接在 `OrderAgent` 的 `.env` 中配置：
  ```dotenv
  DEEP_BASE_URL=https://<your-gateway-domain>/v1
  DEEP_API_KEY=gw-orderagent-prod
  RAGFLOW_API_URL=http://<ragflow-host>
  RAGFLOW_API_KEY=<your-ragflow-api-key>
  ```
- **本机纯 HTTP 联调验证**：利用 `create_order_agent(settings, model=ChatDeepSeek(model=..., api_base="http://127.0.0.1:9000/v1", api_key="gw-orderagent-prod", use_responses_api=False))` 即可无修改业务代码直连本机网关，同时保持 `OrderAgent` 生产配置校验器强制 HTTPS 的安全基线不受破坏。

### 步骤 3：演练真实云端主备熔断切换（DeepSeek → Qwen）
```powershell
# 1) 手动将 DeepSeek 主节点熔断置 OPEN（或在 Dashboard 点击 Trip）
curl -X POST http://127.0.0.1:9000/admin/circuit-breakers/deepseek-primary/trip -H "X-Admin-Key: gw-admin-secret"

# 2) 在 OrderAgent 商城前端发起真实售后咨询（此时流量全自动切往 Qwen 备模型，用户零感知）

# 3) 查看网关实时统计，确认 qwen-backup 承接流量且错误数为 0
uv run llmgateway stats --url http://127.0.0.1:9000 --admin-key gw-admin-secret

# 4) 复位主节点熔断器恢复正常路由
curl -X POST http://127.0.0.1:9000/admin/circuit-breakers/deepseek-primary/reset -H "X-Admin-Key: gw-admin-secret"
```

---

## 4. 场景三：缓存 A/B 对比自动化验收（`agentstress compare`）

```powershell
# 1) 关闭缓存跑基线
cd e:\llmGateWay
uv run llmgateway serve --config configs/gateway_local_mock.yaml --port 8099 --no-cache
# 另一终端运行 agentstress 记录 baseline 目录

# 2) 开启缓存跑候选
uv run llmgateway serve --config configs/gateway_local_mock.yaml --port 8099
# 另一终端运行相同预设记录 candidate 目录

# 3) 一键输出 A/B 差异与 IMPROVED / REGRESSED 判定
cd e:\fightProfile\agentStress
uv run agentstress compare <baseline>/summary.json <candidate>/summary.json
```

---

## 5. 核心运维接口与 Docker 容器化速查

| 端点 / 命令 | 用途 |
| :--- | :--- |
| `POST /v1/chat/completions` & `/chat/completions` | OpenAI / DeepSeek 兼容对话接口（支持流式 SSE、`tools`、`json_object`、`thinking`） |
| `GET /v1/models` | 列出网关已注册的模型别名与供应商映射 |
| `GET /api/health` & `/health` | 健康与就绪探针（含数据库与健康上游数量，全部熔断时返回 `503 degraded`） |
| `GET /metrics` | Prometheus Text 0.0.4 指标暴露（可直接接入 Prometheus + Grafana） |
| `GET /admin/overview` | 实时 JSON 聚合总览（KPI、熔断器状态、缓存命中、租户成本、最近请求） |
| `POST /admin/circuit-breakers/{provider}/{trip\|reset}` | 运维手动熔断演练 / 一键恢复 |
| `POST /admin/cache/clear` | 一键清空 Tier 1 + Tier 2 两级缓存 |
| `GET /` & `/dashboard` | 零外部 CDN 自包含暗黑运维控制面板 |
| `docker compose up --build` | 容器化一键拉起 `llmGateWay`（内置 `/api/health` Docker 健康检查） |

---

## 6. 面试 / 答辩高光演示剧本与高频追问应答

### 3 分钟现场高光演示路线
1. **第 1 分钟（控制台与架构图）**：打开 `http://127.0.0.1:9000/dashboard` 并展示三项目拓扑图，说明 `OrderAgent` 如何零代码改造接入 `llmGateWay`。
2. **第 2 分钟（60% 混沌故障零报错演示）**：启动 `gateway_chaos_failover.yaml` + `agentstress run presets/llm_gateway_stream.yaml --fail-on-slo`，实时观看控制台主节点自动熔断变红（`OPEN`）、备节点接管、压测端输出 **`0.00%` 错误率 + `SLO PASSED`**。
3. **第 3 分钟（白盒报告与真实云端数据）**：双击展示 `agentStress` 生成的自包含 `report.html` 与 Chrome Perfetto `trace.json`，亮出真实云端 DeepSeek 缓存 **-99.4% P50 延迟 / -97.9% 单请求成本** 以及在线 RAGFlow 白盒拆解数据。

### 面试官高频追问参考要点
- **Q1：流式 SSE 响应已经发出 200 了，中途上游报错怎么切换？**
  - 答：一旦 200 响应头发出就无法切后端，所以我们设计了 **First-Chunk Peek（首块探测）**：拉取首个有效 chunk 成功后再提交 `StreamingResponse`；首块前的 502/429/超时/空流全部透明切换至下一候选节点，首块之后的流中断则按标准 SSE Error 帧优雅收尾并计入熔断器。
- **Q2：为什么语义缓存不直接套在所有 Agent 请求上？**
  - 答：实战 Benchmark D1 证明，带 `tools` 和 `response_format` 的多轮 Agent 请求如果做模糊语义复用，极易把用户 A 的工具调用参数或订单判断错配给用户 B；此外售后存在电池发烫/鼓包等热安全风险。因此网关在设计上对含工具/结构化输出的请求主动关闭语义缓存，并在语义检索中强制校验热安全词集合完全一致。
- **Q3：在真实压测中遇到过印象最深的性能或并发坑是什么？**
  - 答：有两个典型系统级问题——一是 `agentStress` 的 `EventLoopMonitor` 帮我们揪出 Windows `httpx` 每次新建客户端同步加载系统证书库阻塞主事件循环 **294ms**（通过 `@lru_cache` 共享 `SSLContext` 根除）；二是联调 `OrderAgent` + 在线 RAGFlow 时，白盒日志直接量化出质量排障关闭思考仅 **609ms** 而退货条款开启深度思考高达 **14s**，为后续分层路由优化提供了精准数据抓手。
