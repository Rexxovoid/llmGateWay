# AI 客服工程三部曲：全景综合项目报表

> **覆盖项目群**：`OrderAgent`（企业级多轮售后客服 Agent） + `agentStress`（AI Agent 专精全链路压测与诊断平台） + `llmGateWay`（企业级 OpenAI/DeepSeek 兼容 AI 网关）
> **报告日期**：2026-12-22 | **验证状态**：三项目独立单测 **1,210 项全绿** + 本机真实 TCP 离线高吞吐（A/B/C）与**真实在线 RAGFlow + 云端 DeepSeek/Qwen（D1/D2/D3）** 6/6 基准全数 PASS
>
> **完整 5 卷分册团队详细报表**：
> - [`00_EXECUTIVE_SUMMARY.md`](team_report/00_EXECUTIVE_SUMMARY.md)（团队总报表与成果总览）
> - [`01_SYSTEM_ARCHITECTURE_AND_LOGIC.md`](team_report/01_SYSTEM_ARCHITECTURE_AND_LOGIC.md)（三项目功能矩阵与架构设计思路）
> - [`02_TRI_PROJECT_LIVE_TEST_REPORT.md`](team_report/02_TRI_PROJECT_LIVE_TEST_REPORT.md)（6 组联调压测全量实测报表，含在线 RAGFlow + 真 DeepSeek/Qwen）
> - [`03_BUGS_AND_SOLUTIONS_POSTMORTEM.md`](team_report/03_BUGS_AND_SOLUTIONS_POSTMORTEM.md)（14 个跨项目真实 Bug 狩猎与工程复盘）
> - [`04_OPERATIONS_AND_DEMO_PLAYBOOK.md`](team_report/04_OPERATIONS_AND_DEMO_PLAYBOOK.md)（部署运维手册与现场演示剧本）

---

## 1. 项目群全景总览

本项目群围绕**「生产级大模型应用工程化」**构建了从上层业务编排、到底层模型治理、再到高并发抗压验收的完整铁三角体系：

| 维度 | 项目 1：OrderAgent | 项目 2：agentStress | 项目 3：llmGateWay |
| :--- | :--- | :--- | :--- |
| **定位角色** | **业务应用层**：电商数码售后多轮智能客服 + 经验进化后台 | **质量保障与压测层**：面向 Agent & AI 网关的异步压测、白盒归因与混沌验收平台 | **模型基础设施层**：多模型统一接入、智能路由、熔断容灾、语义缓存、护栏与成本治理网关 |
| **GitHub 仓库** | [`Rexxovoid/customer-service-AgentV1`](https://github.com/Rexxovoid/customer-service-AgentV1) | [`Rexxovoid/agentStress`](https://github.com/Rexxovoid/agentStress) | [`Rexxovoid/llmGateWay`](https://github.com/Rexxovoid/llmGateWay) |
| **核心技术栈** | Python 3.12, LangChain `deepagents`, LangGraph, FastAPI, SQLite, 混合 RAG（规则+模型） | Python 3.12, `asyncio`, `httpx`, Pydantic v2, Typer + Rich, 自包含 HTML/SVG 报告, Chrome Trace | Python 3.12, FastAPI, `httpx`, Pydantic v2, SQLite WAL, Prometheus 0.0.4, 暗黑实时 Dashboard |
| **交付分支规范** | `codex/structure-v1`（6 个结构化与真机验收提交） | `main` + 10 个功能/修复分支 + `v0.1.0` | `main` + 9 个功能/修复/文档分支 + `v0.1.0` |
| **自动化测试基线** | **960 passed** (`ruff` 0 errors) | **121 passed** (`ruff` 0 errors, 0 warnings) | **129 passed** (`ruff` 0 errors, 0 warnings) |
| **核心企业亮点** | 显式质量状态机、规则+模型混合检索、单会话并发锁(409)、CSRF/多用户隔离、经验闭环进化 | 闭环 VU + 开环泊松 RPS 压测、SSE TTFT/TPOT/ITL 拆解、OrderAgent 日志白盒关联、100 分健康评分与 A/B Diff | 多策略路由 + 三态熔断 + SSE 首块切换、Exact+Semantic 两级缓存(热安全防误击)、PII/注入护栏、多租户成本账本 |

**三项目合计工程规模**：
- **自动化测试总数**：`960 + 121 + 129 =` **`1,210` 项全绿**；
- **代码规范**：三个仓库均通过 `ruff` 零告警静态检查，具备完整 CI Workflow 与零外部 CDN 可视化界面；
- **零密钥合规**：全链路未提交任何 `.env`、真实 API Key 或运行时 SQLite 数据文件。

---

## 2. 三项目联动架构与协议契约

### 2.1 全链路数据流、控制流与可观测性拓扑

```mermaid
flowchart TB
    subgraph L1["压测与质量验收层 — agentStress"]
        ENG["异步负载引擎<br/>Closed-VU / Open-RPS (Poisson)"]
        SCEN["7 大业务与混沌场景<br/>(多轮质保/订单/热安全/409并发锁/管理端/SSE流)"]
        CORR["白盒日志关联器 + 100分诊断引擎<br/>HTML报告 / Chrome Trace / A/B Compare"]
        ENG --> SCEN
    end

    subgraph L2["业务应用层 — OrderAgent"]
        WEB["FastAPI Web & Admin<br/>Session Auth / CSRF / 单会话409锁"]
        GRAPH["DeepAgents + LangGraph 状态机<br/>显式质量决策 + 混合RAG + 经验进化"]
        OALOG["脱敏业务追踪日志<br/>orderagent_logs/agent/*.json"]
        WEB --> GRAPH --> OALOG
    end

    subgraph L3["模型网关基础设施层 — llmGateWay"]
        AUTH["虚拟 Key 鉴权 & 双令牌桶 RPM/TPM/预算"]
        GUARD["安全护栏 (PII 脱敏 / Prompt Injection)"]
        CACHE["两级缓存<br/>Tier 1 SHA-256 + Tier 2 双语语义(热安全隔离)"]
        ROUTE["ModelRouter (WRR / EWMA / Priority)<br/>+ 三态熔断器 + SSE 首块透明切换"]
        OBS["SQLite WAL 成本账本 / Prometheus /metrics<br/>gateway_logs/gateway/*.json / 实时 Dashboard"]
        AUTH --> GUARD --> CACHE --> ROUTE --> OBS
    end

    subgraph L4["上游模型层"]
        P1["Primary: DeepSeek / MockPrimary"]
        P2["Backup: Qwen / MockHealthyBackup"]
    end

    SCEN -->|"HTTP + Cookie + X-CSRF-Token<br/>(业务链路压测)"| WEB
    SCEN -.->|"OpenAI SSE 直连<br/>(缓存 A/B & 混沌故障压测)"| AUTH
    GRAPH -->|"官方 ChatDeepSeek<br/>POST /v1/chat/completions + Bearer Virtual Key"| AUTH
    ROUTE --> P1
    ROUTE -->|Failover| P2
    OALOG -.->|"白盒请求 ID 关联"| CORR
    OBS -.->|"网关成本/缓存/熔断审计"| CORR
```

### 2.2 跨项目协议与联动契约

1. **业务 → 网关零侵入契约（`OrderAgent → llmGateWay`）**：
   - `OrderAgent` 使用官方 `langchain_deepseek.ChatDeepSeek(model="deepseek-chat", api_base="<gw>/v1", api_key="<virtual-key>", use_responses_api=False)` 发起标准 OpenAI `POST /v1/chat/completions` 请求（携带完整工具 schema 如 `query_order`、`query_quality_support`、`handoff_to_human`）；
   - `llmGateWay` 同时开放 `/v1/chat/completions` 与 `/chat/completions`，透传全部 OpenAI/DeepSeek 扩展字段，并在响应头回传 `X-Request-ID`、`X-Gateway-Provider`、`X-Gateway-Cache`、`X-Gateway-Cost-USD`、`X-Gateway-PII-Redacted`。
2. **压测 → 业务白盒联动契约（`agentStress → OrderAgent`）**：
   - `agentStress` 的 `OrderAgentClient` 自动完成登录 Cookie + `X-CSRF-Token` 鉴权，并支持多用户池轮询与**跨用户数据泄漏校验（Cross-User Leak Detector）**；
   - 压测结束后，白盒关联器直接扫描 `orderagent_log_dir/agent/*.json`，将客户端端到端耗时拆解为 `server_turn_ms`、`tool_ms`、`rag_total_ms` 与 `client_overhead_ms`，定位真实瓶颈。
3. **压测 → 网关流式与治理联动契约（`agentStress → llmGateWay`）**：
   - `agentStress` 的 `OpenAIGatewayClient` 逐帧解析标准 SSE 流，精确统计 `TTFT`（首字延迟）、`TPOT`（每 Token 延迟）、`ITL`（帧间抖动）与 `tokens/s`；
   - 通过 `agentstress compare baseline/summary.json candidate/summary.json` 自动化量化 `llmGateWay` 缓存开关、路由策略或模型升级带来的收益与回归。

---

## 3. 最终全链路实测成果报表

> 以下所有数据均于 **2026-12-22** 在本机通过真实进程与真实 TCP 端口（`127.0.0.1`）端到端实测生成，原始审计记录已完整留档，绝无估算或编造数据。

### 3.1 Benchmark A：AI 网关两级缓存价值实测（`agentStress → llmGateWay` A/B Compare）

验证目标：在高并发口语化重复与改写提问场景下，量化 `llmGateWay` Tier 1 精确缓存 + Tier 2 双语语义缓存对延迟、TTFT、吞吐与 Token 成本的真实收益。

| 评估维度 | Cache OFF（基线） | Cache ON（双级缓存） | 变化幅度 | 结论 |
| :--- | :---: | :---: | :---: | :---: |
| 负载模型 / 总请求数 | `open_rps 18/s` / `144` | `open_rps 18/s` / `144` | 相同负载与随机种子 | 严格 A/B 对照 |
| 客户端错误率 | `0.00%` (0/144) | `0.00%` (0/144) | `0.00%` | 零故障 |
| 端到端延迟 **P50** | `49.24 ms` | **`4.36 ms`** | **`-91.15%`** | 11.3x 提速 |
| 端到端延迟 **P95** | `50.39 ms` | **`5.39 ms`** | **`-89.31%`** | 9.3x 提速 |
| 首字延迟 **TTFT P50** | `47.64 ms` | **`3.79 ms`** | **`-92.04%`** | 亚 5ms 秒回 |
| 首字延迟 **TTFT P95** | `48.90 ms` | **`4.82 ms`** | **`-90.14%`** | 显著改善体验 |
| 平均流式吞吐 | `1,875.87 tok/s` | **`18,957.95 tok/s`** | **`+910.62%`** | **10.1x 吞吐** |
| 缓存命中明细 | 0（已关闭） | **117 Exact + 23 Semantic**（4 Miss） | 命中率 **`97.2%`** | 双级协同生效 |
| 实际回源 Token 消耗 | `14,702 tokens` | **`379 tokens`** | **`-97.42%`** | 极低上游压力 |
| 估算上游成本 (USD) | `` `$0.013922` `` | **`` `$0.000355` ``** | **`-97.45%`** | **节省 97.5% 费用** |
| `agentstress compare` 判定 | — | — | — | **`IMPROVED`** |

### 3.2 Benchmark B：高故障率混沌容灾实测（`agentStress → llmGateWay` Chaos Failover）

验证目标：主模型上游出现 **60% 概率 HTTP 502 故障** 且关闭缓存时，验证网关熔断器与 SSE 首块透明切换能否守住终端用户零感知。

| 指标项 | 实测结果 | 工程解读 |
| :--- | :---: | :--- |
| 注入故障强度 | Primary `mock-unstable-primary` **60% 502 故障率** | 远超常规生产抖动的极端混沌条件 |
| 客户端成功 / 失败 | **`128 / 0`**（错误率 **`0.00%`**） | 100% 屏蔽上游 502，SLO 全部 `PASS` |
| 客户端 P50 / P95 / TTFT P95 | `18.14 ms` / `19.06 ms` / `16.90 ms` | 熔断后直接绕过故障节点，尾延迟稳定无毛刺 |
| 主节点熔断状态 | **`OPEN`**（8 次请求失败 5 次） | 达到阈值快速熔断，停止继续冲击病态上游 |
| 透明故障切换次数 | **5 次**（全部在 SSE 首块发出前无缝切至备节点） | 客户端无断流、无残缺 JSON 帧 |
| 备节点承接表现 | `mock-healthy-backup` `CLOSED`，承接 **125 次** / 0 失败 | 备节点平稳接管全部流量 |
| Prometheus 熔断指标 | `llmgateway_circuit_breaker_state{provider="mock-unstable-primary"} 2` | 监控告警体系可直接对接 Grafana / Alertmanager |

### 3.3 Benchmark C：全链路三项目闭环实测（`agentStress → OrderAgent → llmGateWay`）

验证目标：同时拉起真实隔离的 `OrderAgent` 与开启虚拟 Key 鉴权/缓存/账本的 `llmGateWay`，用 `agentStress` 并发驱动 6 大售后与管理场景，验证全链路稳定性、并发锁安全性、缓存穿透收益与双端可观测性关联。

#### (1) 端到端总览

| 链路层级 | 核心实测指标 | 实测值 | 验收判定 |
| :--- | :--- | :--- | :---: |
| **`agentStress → OrderAgent` 业务侧** | 总请求 / 意外错误率 / 吞吐 | `596` 次（552 个 `200` + 44 个预期 `409` 并发锁） / **`0.00%`** / **`49.16 RPS`** | PASS |
| **`agentStress → OrderAgent` 业务侧** | 延迟 P50 / P95 / P99 / Max | `55.44 ms` / `151.61 ms` / `205.39 ms` / `230.60 ms` | PASS (`P95 <= 5000ms`) |
| **`agentStress → OrderAgent` 白盒诊断** | 日志关联率 / 跨用户泄漏 / 评分 | **`100.0%`** / **`0` 泄漏** / **`86/100 (Grade B)`**，`safe_rps=39.32` | PASS（4/4 SLO 全绿） |
| **`OrderAgent → llmGateWay` 网关侧** | 实际模型调用 / 错误数 / 延迟 | **`263` 次真实 `ChatDeepSeek` 调用** / **`0` 错误** / P50 **`0.58 ms`** / P95 `33.70 ms` | PASS |
| **`OrderAgent → llmGateWay` 治理侧** | 缓存命中 / 租户成本 / 脱敏日志 | 精确命中 `174` 次（**`66.2%`**）/ 租户 `orderagent` `630,801` tok (`` `$0.176907` ``) / `263` 份日志 | PASS |

#### (2) `OrderAgent` 6 大业务与混沌场景分项延迟（全部 0 意外错误）

| 压测场景 | 请求数 | 意外错误 | P50 延迟 | P95 延迟 | 验证重点 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| `catalog_browse` | 36 | 0 | `23.02 ms` | `65.81 ms` | 商城首页、商品详情与订单列表高并发读 |
| `admin_evolution_load` | 50 | 0 | `39.71 ms` | `93.65 ms` | 管理员鉴权、经验进化面板与模拟质检接口 |
| `concurrency_chaos` | 166 | 0 | `48.74 ms` | `136.43 ms` | 同会话双并发抢锁，精准校验 44 次预期 `HTTP 409`（`ChatConflict`）无死锁 |
| `order_and_return_policy` | 116 | 0 | `57.12 ms` | `173.21 ms` | 订单查询、七天无理由退货与质保政策工具调用 |
| `safety_fast_handoff` | 60 | 0 | `61.00 ms` | `146.91 ms` | 发烫/焦味/鼓包热安全快通道与人工转接 |
| `quality_multiturn` | 168 | 0 | `74.47 ms` | `154.94 ms` | 多轮状态机排障 + `ChatDeepSeek` 经由 `llmGateWay` 推理与工具调用 |

#### (3) 白盒日志耗时拆解与产成品清单
- **服务端白盒分解**：`server_turn_ms` P50=`34.16 ms` / P95=`114.41 ms`，其中工具执行 `tool_ms`（26 次工具调用）P50 仅 **`2.86 ms`**；完整落盘 237 份 `orderagent/agent/*.json` + 263 份 `gateway/*.json`；
- **单次压测自动产出 7 类交付物**：`summary.json`、`requests.csv`、`timeseries.csv`、`report.md`、`report.html`、`diagnostics.json`、`trace.json`（可直接拖入 Chrome `chrome://tracing` 或 Perfetto 查看毫秒级并发瀑布图）。

### 3.4 Benchmarks D1 / D2 / D3：全真在线 RAGFlow + 云端 DeepSeek / Qwen 生产链路实测

在您开启真实在线 RAGFlow 知识库服务（`rag_mode=remote`，`评测基础知识库` / `售后助手`）与云端 DeepSeek (`deepseek-v4-flash`) / 阿里云 Qwen (`qwen3.8-flash`) 环境下，团队进一步完成了 3 组全真生产链路验证（隔离临时 SQLite、对在线知识库严格只读）：

| 实测项 | 核心实测战果 | 结论 |
| :--- | :--- | :---: |
| **D1：全真三项目闭环**<br/>(`agentStress → OrderAgent [LIVE RAGFlow] → llmGateWay → LIVE DeepSeek`) | 91 请求（87 个 `200` + 4 个预期 `409` 并发锁），**`0.00%` 意外报错**，**0 跨用户泄漏**，4/4 SLO 全绿；**100% 白盒 RAG 拆解**：`binding P50=0.01ms`（30s 缓存生效）、`retrieval P50=597.93ms`、`selection P50=609.18ms`、`rag_total P50=1,365.35ms`；网关承接 54 次真 DeepSeek 调用（0 错，`329,327` tok，`` `$0.103690` ``） | **PASS** |
| **D2：真云端主备熔断切换**<br/>(`DeepSeek OPEN → Qwen 接管 OrderAgent+RAGFlow`) | 手动将 `deepseek-primary` 熔断置 `OPEN` 后，真实用户咨询经 `OrderAgent + 在线 RAGFlow → llmGateWay` 无感切至阿里云 **`qwen3.8-flash`**（`1,561.7 ms`, HTTP 200），状态机验证证据通过并精准澄清：`「您连接的是手机还是电脑？」` | **PASS** |
| **D3：真云端 DeepSeek 缓存 A/B**<br/>(`agentstress compare` OFF vs ON) | 10s 内请求从 21 增至 **193**（吞吐 **`1.92 → 19.30 RPS, +907.47%`**），延迟 **P50 `922.78 → 5.58 ms (-99.40%)`**、**P95 `1,122.36 → 7.88 ms (-99.30%)`**、**TTFT P95 `-98.22%`**、流式吞吐 **`100.16 → 17,712.56 tok/s (+17,584.80%)`**，命中率 **`97.9%`**（65 Exact + 124 Semantic），单请求云端成本直降 **`-97.92%`** | **`IMPROVED`** |

> 完整分项表、白盒归因分析及 14 个跨项目 Bug 深度复盘请见分册 [`docs/team_report/02_TRI_PROJECT_LIVE_TEST_REPORT.md`](team_report/02_TRI_PROJECT_LIVE_TEST_REPORT.md) 与 [`docs/team_report/03_BUGS_AND_SOLUTIONS_POSTMORTEM.md`](team_report/03_BUGS_AND_SOLUTIONS_POSTMORTEM.md)。

---

## 4. 跨项目 Bug 狩猎与工程复盘精选

三项目联动测试的价值不仅在于「跑出漂亮数字」，更在于**用真实流量把静态单测难以发现的系统级 Bug 全部提前揪出来**：

| 阶段 / 归属项目 | 真实发现的缺陷 | 根因与修复措施 |
| :--- | :--- | :--- |
| **OrderAgent 真机双端三轮验收** | 聊天抽屉长文本溢出、管理后台诊断信息含糊、退货标点解析边界、`EVO-*` 规则优化草稿误触发 | 经真实 Chrome 商城页 + 经验进化后台 3 轮自动化交互验证，逐轮修复并补充回归单测至 **960 项全绿** |
| **agentStress 实测 OrderAgent** | 首轮真实联调报错率 46%（403/409/422） | 发现真实 OrderAgent 在已登录 `GET` 路由也强制校验 `X-CSRF-Token`、`/api/reset` 仅返回 `{"ok": true}` 需客户端清空 `conversation_id`、管理端模拟品类枚举为 `headphones/mice/keyboards`；对齐协议后错误率直降至 **`0.00%`** |
| **agentStress SSE 压测** | `EventLoopMonitor` 捕获到 294ms 事件循环阻塞并导致 TTFT SLO 失败 | 定位为 Windows 下 `httpx.AsyncClient(verify=True)` 每次新建均同步调用 `ssl.create_default_context()` 扫描系统证书库（50~100ms/VU）；通过进程级 `@lru_cache(maxsize=1)` 缓存 `SSLContext` 彻底根除，并同步复用到 `llmGateWay` |
| **llmGateWay 6 分支合入集成** | 反射式装配导致 `RateLimiter` / `CircuitBreaker.snapshot` / `TwoTierCache.store` 签名漂移，且流式透传漏取 `StreamChunkEvent.sse_line` | 移除反射猜测改用强类型直连装配，统一 SSE 帧提取与缓存写入契约，并建立零 Stub 全栈 E2E 测试锁死接口 |
| **三项目联调首跑阻塞** | Benchmark A 跑到第 15 个请求后 50 个并发全部卡死 30s 超时 | Windows 4KB `subprocess.PIPE` 未消费导致 `uvicorn` 写日志阻塞事件循环；改为文件重定向并直启 `python.exe -m llmgateway.cli` 后瞬间恢复 4ms 响应 |
| **缓存 A/B 对比吞吐反常** | 开缓存后 P50 降 91%，但 `avg_tokens_per_second` 从 1,916 降至 519 | 缓存 SSE 回放默认省略了 `usage` 导致压测端退化按 chunk 数估算吞吐；对齐实时流默认回放 `usage` 后，吞吐跃升至 **`18,957.95 tok/s`（+910.62%）** |

---

## 5. 工程方法论与多 Agent 并行交付体系

1. **Git Worktree + 多专精 Agent 并行开发**：
   - 先在 `main` 冻结 `models.py` 与 `config.py` 共享契约，再拆分 6 个低耦合子系统到独立 `git worktree` 并行编码与单测，显著缩短交付周期；
   - 所有功能、缺陷修复与文档均通过独立分支开发并采用 `git merge --no-ff` 合入，完整保留可审计演进图谱。
2. **契约先行 + 零 Stub 全栈集成兜底**：
   - 并行开发最大的隐患是子系统间隐式接口漂移（如上述 Bug #1~#4）；在全部子分支合入 `main` 后强制补齐**零 Stub 全栈 E2E 测试**与**真实 TCP 联调压测**，形成双保险。
3. **SLO 驱动的质量门禁（Quality Gate）**：
   - 将压测转化为带 `--fail-on-slo` 退出码的自动化门禁（错误率、P95、TTFT P95、5xx 率、跨用户零泄漏），可直接接入 CI/CD 流水线。

---

## 6. 简历亮点提炼与 3 分钟现场演示指南

### 6.1 简历项目描述参考（可直接选用）

- **项目群定位**：独立主导设计并落地 **「AI 售后客服工程三部曲」**——涵盖业务编排层（`OrderAgent`）、模型治理网关层（`llmGateWay`）与异步压测诊断层（`agentStress`），累计 **1,210 项全绿自动化测试** 与完整 CI/Docker/实时控制台交付。
- **核心架构与量化成果**：
  - **应用层（OrderAgent）**：基于 LangGraph / DeepAgents 重构显式质量状态机与「规则 + 模型」混合检索，落实单会话并发锁（HTTP 409）与多用户 CSRF/越权隔离，960 项测试全绿。
  - **网关层（llmGateWay）**：自研 OpenAI/DeepSeek 兼容 AI 网关，实现多策略路由、三态熔断 + SSE 首块透明切换、Exact+Semantic 两级缓存（内置热安全词防误击）、PII/注入护栏与 SQLite WAL + Prometheus 可观测体系；实测两级缓存使 SSE **P50/P95 延迟降低 91.2%/89.3%、吞吐提升 10.1 倍、Token 成本降低 97.5%**；在主上游 **60% 502 故障注入下实现客户端 0.00% 错误率**。
  - **压测层（agentStress）**：自研支持闭环 VU / 开环泊松 RPS 的异步压测框架，提供 SSE `TTFT/TPOT/ITL` 拆解、OrderAgent 服务端日志 100% 白盒关联、Chrome Trace 瀑布图与 A/B Compare 回归判定；实测三项目闭环稳定承载 **49.16 RPS、0.00% 意外错误率、0 跨用户泄漏**，并借助事件循环监控定位修复 Windows TLS 证书重复加载导致的 294ms 阻塞。

### 6.2 面试官 3 分钟一键联调演示路径

1. **展示网关实时控制台（30s）**：启动 `uv run llmgateway serve --config configs/gateway_chaos_failover.yaml`，打开 `http://127.0.0.1:9000/dashboard`。
2. **现场演示 60% 故障零报错容灾（60s）**：用 `agentstress run presets/llm_gateway_stream.yaml --fail-on-slo` 压测网关，现场观察控制台主节点自动熔断变红（`OPEN`）、备节点无缝接管，终端输出 **0.00% 错误率 + SLO PASSED**。
3. **打开自包含压测报告与架构图（90s）**：直接双击打开 `agentStress` 生成的 `report.html` 与 `trace.json`（Chrome Perfetto），展示缓存 OFF vs ON `-91%` 延迟对比、三项目全链路白盒耗时分解与代码仓 `--no-ff` 分支治理记录。
