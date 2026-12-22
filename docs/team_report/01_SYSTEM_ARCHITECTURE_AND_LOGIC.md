# 01 — 三大项目核心功能矩阵与架构逻辑设计思路

> 本文档系统阐述团队在 **`OrderAgent`**、**`agentStress`**、**`llmGateWay`** 三个项目中具体构建了哪些核心功能，以及每项架构决策背后的工程权衡与逻辑思路。

---

## 1. 三项目全景联动架构

三个仓库严格遵循**关注点分离（Separation of Concerns）**原则，通过标准 HTTP / OpenAI / JSON 脱敏日志契约实现松耦合协作：

```mermaid
flowchart TB
    subgraph S1["项目 2：agentStress（异步压测与白盒诊断平台）"]
        L_ENG["负载调度器<br/>Closed-VU / Open-RPS (Poisson) / Step-Breakpoint"]
        L_SCN["7 大口语化场景套件<br/>商城/质保多轮/退货政策/热安全/409并发锁/管理端/SSE流"]
        L_OBS["EventLoopMonitor + 白盒日志关联器<br/>100分诊断评分 + HTML/SVG + Chrome Trace + A/B Compare"]
        L_ENG --> L_SCN --> L_OBS
    end

    subgraph S2["项目 1：OrderAgent（企业级电商售后客服 Agent）"]
        O_WEB["FastAPI 拆分路由 (shop / admin / health / diag)<br/>Session Cookie + X-CSRF-Token + 单会话 409 并发锁"]
        O_SM["显式质量状态机 decide_quality_action<br/>统一词表 + 规则/模型混合路由 + DeepAgents/LangGraph"]
        O_RAG["RagflowKnowledge (30s 绑定缓存 + 远程混合检索)<br/>fast_selector (thinking=off) / selector (thinking=on)"]
        O_EVO["经验闭环进化库 (SQLite) + 脱敏日志 agent/*.json"]
        O_WEB --> O_SM --> O_RAG
        O_SM --> O_EVO
    end

    subgraph S3["项目 3：llmGateWay（OpenAI/DeepSeek 兼容 AI 网关）"]
        G_SEC["虚拟 Key 鉴权 + 模型白名单 + 并发信号量<br/>原子双令牌桶 (RPM/TPM/24h预算) + PII/注入护栏"]
        G_CAC["两级缓存<br/>Tier 1 SHA-256 精确 + Tier 2 双语 TF 语义 (热安全隔离)"]
        G_RTR["ModelRouter (Priority / Smooth WRR / EWMA)<br/>三态熔断器 + SSE 首块缓冲前透明 Failover"]
        G_OBS["SQLite WAL 成本账本 + Prometheus /metrics<br/>gateway/*.json 脱敏追踪 + 零 CDN 实时控制台"]
        G_SEC --> G_CAC --> G_RTR --> G_OBS
    end

    subgraph S4["云端 / 离线后端层"]
        UP_RAG["在线 RAGFlow 服务器<br/>(评测基础知识库 / 售后助手)"]
        UP_DS["Primary: DeepSeek API (deepseek-v4-flash)"]
        UP_QW["Backup: Qwen DashScope API (qwen3.8-flash)"]
        UP_MK["Offline: MockEchoProvider (工具/JSON/SSE/混沌故障)"]
    end

    L_SCN -->|"HTTP + Cookie + CSRF<br/>(业务链路压测)"| O_WEB
    L_SCN -.->|"OpenAI SSE 直连<br/>(缓存 A/B & 混沌压测)"| G_SEC
    O_SM -->|"ChatDeepSeek<br/>POST /v1/chat/completions"| G_SEC
    O_RAG -->|"RAGFlow REST API<br/>(只读向量+全文混合检索)"| UP_RAG
    O_RAG -->|"RuleSelection json_mode<br/>经由同一 ChatDeepSeek 客户端"| G_SEC
    G_RTR --> UP_DS
    G_RTR -->|Failover| UP_QW
    G_RTR -.->|离线模式| UP_MK
    O_EVO -.->|"request_id 白盒关联"| L_OBS
    G_OBS -.->|"成本 / 缓存 / 熔断对账"| L_OBS
```

---

## 2. 项目 1：`OrderAgent` — 核心功能与架构重构逻辑

### 2.1 我们做了什么（`codex/structure-v1`）

1. **批 1 — 质量咨询显式状态机重构**：
   - 将原本约 570 行高耦合的 `query_quality_support` 拆分为**纯函数决策层** `decide_quality_action(ctx) -> QualityDecision`（无 IO，显式枚举 `ADVISE / CLARIFY / ASK_LAST_RESULT / OFFER_HANDOFF / HANDOFF`）与**执行层**（仅负责 `repository.find`、人工转接与状态组装）；
   - 将混杂在 `clarification_history` 中的内部状态标记迁移为独立结构化字段 `support_flags`，同时向后兼容旧检查点历史列表；
   - 废除基于消息名的脆弱判断（`deterministic_quality_safety_query`），改为受 Schema 与预检约束的显式上下文传递，防止模型伪造绕过热安全护栏；
   - 新增全分支覆盖的表驱动单元测试，并产出重构前后状态转换契约文档。
2. **批 2 — 规则词表收敛与「规则 + 模型」分层设计**：
   - 盘点并收敛 `support_symptoms.py`、`tool_policy.py`、`support_tools.py` 中的分散正则为单一真源（Single Source of Truth），用全量用例验证输入输出严格等价；
   - 落地分层决策机制：**确定性规则**守住底线（热安全词、PII 隐私、订单越权与权限边界），**结构化模型选择器**承接语义弹性（口语否定、换题、已试步骤识别），彻底摆脱“修一个 Bug 补一条正则”的维护泥潭。
3. **批 3 — 大文件纯移动拆分**：
   - 将 `web.py` 拆分为 `web_routes/{shop,admin,health,diagnostics}.py` 四大路由模块；
   - 将 `tool_policy._deterministic_quality_response` 拆为首轮、补答、反馈、安全四个职责单一的子函数；
   - 按主题拆分 `test_support_latency_and_handoff.py`，全部保持纯移动、零断言修改。
4. **真机 Chrome 双端 3 轮 Teamwork 验收修复**：
   - 覆盖商城聊天与管理员经验进化双核心场景，修复 RAG 选择器解析鲁棒性、聊天抽屉长文本溢出、退货标点解析边界、管理员诊断可读性及 `EVO-*` 优化草稿误生成等问题，累计 **960 项测试全绿**。

### 2.2 关键设计亮点与性能机制
- **单会话并发锁（HTTP 409 `ChatConflict`）**：防止同一用户在上一轮 Agent 推理未结束时重复提交消息导致 LangGraph Checkpointer 状态错乱。
- **双通道 RAGFlow 选择器**：`RagflowKnowledge` 内置 30 秒 TTL 绑定缓存（将 `binding_ms` 从 311ms 压至 `0.01ms`），并对高频质量排障启用 `fast_selector`（`thinking: disabled`，实测 P50 仅 `609ms`），而对复杂退货/质保条款保留 `thinking: enabled` 深度校验。

---

## 3. 项目 2：`agentStress` — 核心功能与设计逻辑

### 3.1 为什么不直接用 Locust / k6？
通用 HTTP 压测工具面向无状态 REST API，在测试 **AI Agent + LLM 网关** 时存在 4 大天然盲区：
1. 无法原生拆解 SSE 流式 Token 指标（`TTFT / TPOT / ITL / tokens/s`）；
2. 无法执行多轮有状态会话与 `OrderAgent` 的 3 步登录 CSRF 轮换握手，也无法自动校验**多用户并发下的跨用户订单越权泄漏**；
3. 无法将“预期内 409 并发锁冲突”与“意外 5xx 故障”区分开来做混沌断言；
4. 仅有黑盒客户端延迟，无法关联 Agent 服务端内部究竟卡在 RAG 检索、模型选择还是工具执行。

### 3.2 核心模块与逻辑设计
- **双负载模型引擎（`engine/`）**：
  - **Closed-VU（闭环并发用户）**：模拟真实在线客服并发会话（支持 `constant / ramp / spike / step` 波形及随机思考时间）；
  - **Open-RPS（开环到达率 + 泊松到达过程）**：消除闭环测试的“协调遗漏（Coordinated Omission）”失真，精准施压网关固定 QPS；
  - **Step-Breakpoint 自动寻拐点**：阶梯加压并自动探测吞吐饱和点与延迟恶化拐点（`saturation_point`）。
- **双协议异步适配器（`adapters/`）**：
  - `OrderAgentClient`：完整封装 Cookie + `X-CSRF-Token` 轮换、`/api/reset` 会话重置与 6 大口语化业务/混沌场景；
  - `OpenAIGatewayClient`：逐帧 SSE 解析器，实时提取 `TTFT / TPOT / ITL` 与 `usage` 吞吐；
  - **进程级 `SSLContext` 缓存**（`resolve_httpx_verify`）：根除 Windows 并发 `httpx` 客户端重复读取系统证书库导致的事件循环卡顿。
- **白盒日志关联器与诊断引擎（`correlator/`, `diagnostics/`, `reporting/`）**：
  - 按 `request_id` 关联 `orderagent_log_dir/agent/*.json`，自动计算 `binding_ms / retrieval_ms / selection_ms / rag_total_ms / tool_ms / server_turn_ms / client_overhead_ms` 分位数并判定 `primary_bottleneck`；
  - 内置 `EventLoopMonitor` 监控压测机自身事件循环延迟与 RSS 内存，避免压测机过载污染数据；
  - 每次运行自动产出 **7 类交付物**：`summary.json`、`requests.csv`、`timeseries.csv`、`report.md`、零 CDN 交互式 `report.html`、`diagnostics.json`（100 分 A-F 健康评分 + `safe_rps`）以及可直接拖入 Chrome Perfetto 的 `trace.json`；
  - 内置 `agentstress compare` 命令，自动化完成基线 vs 候选版本的 A/B 回归/优化判定。

---

## 4. 项目 3：`llmGateWay` — 核心功能与设计逻辑

### 4.1 9 步数据面处理管线（`app.py`）
每一笔 `/v1/chat/completions` 或 `/chat/completions` 请求依次通过：
1. **链路追踪与虚拟 Key 鉴权**：透传/生成 `X-Request-ID`，常时间比对（`hmac.compare_digest`）校验租户虚拟 Key 与模型白名单（401/403）；
2. **全局并发闸门**：非阻塞检测 `asyncio.Semaphore`，超载立即快速失败返回 `503 + Retry-After` 保护进程不被压垮；
3. **原子双令牌桶限流与预算守卫（`resilience/rate_limiter.py`）**：单锁原子校验 `24h USD 预算 → RPM → TPM`，任一不通过则**绝不扣减其它维度配额**，返回 `429 + Retry-After + X-RateLimit-Remaining-*`；请求结束后按实际 Token 与费用执行精确对账（`reconcile_usage`）；
4. **输入安全护栏（`guardrails/security.py`）**：截断超限 `max_tokens_cap`、拦截超长输入、按特异到泛化顺序对用户消息执行 PII 脱敏（手机号/座机/身份证/邮箱/微信/QQ/`Bearer`/`sk-*`，避开订单号与常见 App 名误伤），执行中英文 13 类 Prompt Injection 检测（`off / tag / block`）；
5. **两级混合缓存（`cache/two_tier_cache.py`）**：
   - **Tier 1 Exact**：规范化消息/模型/工具/扩展字段后计算 SHA-256，LRU + TTL；
   - **Tier 2 Semantic**：纯内存零外部依赖中英文 2-gram + 英文词元 TF 余弦相似度，严格按 `(model, system_prompt_hash)` 隔离；
   - **安全与防串台边界**：携带 `tools` 或 `response_format` 时自动跳过语义缓存（防止工具调用决策与 JSON Schema 串台）；内置热安全词强守卫（`发烫/烫手/鼓包/焦味/冒烟/起火/漏液/进水`），查询与缓存安全词集合不一致时**绝对拒绝语义命中**；
   - **流式缓存 SSE 回放**：命中缓存的 `stream=true` 请求以标准 OpenAI SSE 帧回放，默认对齐实时流附带 `usage` 字段，并退回预估 TPM 配额、记账成本为 `0`。
6. **多策略路由与三态熔断（`routing/router.py`, `resilience/circuit_breaker.py`）**：支持 `priority_failover`、`weighted_round_robin`（Nginx 平滑加权）与 `least_latency`（EWMA $\alpha=0.3$）；自动过滤 `OPEN` 熔断上游；
7. **上游执行与 SSE 首块前透明故障切换**：
   - 非流式与流式均按候选链自动重试可恢复状态码（`429/500/502/503/504`）与网络/超时异常；
   - **流式首块探测（First-Chunk Peek）**：在返回 `HTTP 200 text/event-stream` 前先拉取首块，若首块前出错或空流则无缝切往备节点，拿到首块即刻透传流并旁路 `_StreamAccumulator` 聚合文本与 `usage`；
8. **上游适配与高保真离线引擎（`providers/`）**：
   - `OpenAICompatibleProvider` 完整保留 `extra="allow"` 字段（原生兼容 DeepSeek `thinking`、`reasoning_content`、`reasoning_effort` 与 Qwen OpenAI 兼容端点）及进程级 `SSLContext` 缓存；
   - `MockEchoProvider` 支持 OpenAI `tool_calls`、`json_object`、热安全告警、可配置 TTFT/抖动与 502/429 混沌注入；
9. **全链路可观测性与控制面（`observability/`, `static/dashboard.html`）**：
   - SQLite WAL 持久化成本账本与按租户费用汇总；
   - 符合 Prometheus Text 0.0.4 规范的 `/metrics`（含 `request_duration_seconds` 与 `ttft_seconds` 直方图、`circuit_breaker_state` Gauge 等）；
   - 原子写入脱敏日志 `<log_dir>/gateway/{request_id}.json`（严禁落盘明文 Prompt 与密钥）；
   - 内置零 CDN 暗黑实时控制台 `/dashboard`，支持运维一键 `Trip / Reset` 熔断器与 `Clear` 缓存。

---

## 5. 跨项目关键设计契约总结

| 接口边界 | 协议与关键字段 | 安全与可靠性保证 |
| :--- | :--- | :--- |
| **`agentStress → OrderAgent`** | Cookie + 3 步 `X-CSRF-Token` 握手、`/api/chat` (`answer`/`cards`/`request_id`)、`/api/reset`、`/api/admin/evolution/*` | 跨用户数据零泄漏断言；预期 `409 ChatConflict` 精准分类；服务端 `agent/*.json` 100% 白盒关联 |
| **`OrderAgent → llmGateWay`** | 标准 OpenAI `POST /v1/chat/completions` + `Authorization: Bearer <virtual-key>`；透传 `tools`、`response_format`、`thinking`、`reasoning_content` | 零侵入替换 `api_base` 即可接入；主备自动熔断切换对业务透明；虚拟 Key 隔离真实 DeepSeek/Qwen 密钥 |
| **`agentStress → llmGateWay`** | OpenAI SSE 流式协议 + `X-Request-ID` + `X-Gateway-*` 响应头 + `/admin/overview` + `/metrics` | `TTFT / TPOT / ITL` 毫秒级精准观测；缓存命中 SSE `usage` 对齐；`agentstress compare` 自动定量验收 |
