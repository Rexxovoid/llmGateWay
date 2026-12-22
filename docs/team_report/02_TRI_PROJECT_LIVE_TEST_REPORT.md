# 02 — 三项目全链路联动测试与性能实测报表

> **测试日期**：2026-12-22 | **测试环境**：Windows 本地真实 TCP 端口（`127.0.0.1`），隔离临时 SQLite/日志目录（**零污染真实库与知识库**）
> **数据真实性承诺**：本文档全部 6 组基准数据均来自实际运行的完整进程与真实网络调用，原始审计 JSON 已留档校验，无任何估算或虚构数值。

---

## 1. 测试矩阵总览

为兼顾**真实云端生产链路验证**与**高吞吐/极端故障抗压极限验证**，团队设计并执行了两大类、共 **6 组端到端联调基准**：

- **Part I — 全真云端生产链路联调（Benchmarks D1 / D2 / D3）**：
  - 真实接入您已开启的在线 **RAGFlow 服务器**（`rag_mode=remote`，知识库：`评测基础知识库`，助手：`售后助手`，只读检索）
  - 真实接入云端主模型 **DeepSeek (`deepseek-v4-flash`)** 与备模型 **阿里云通义千问 Qwen (`qwen3.8-flash`)**
- **Part II — 高吞吐抗压与极端混沌演练（Benchmarks A / B / C）**：
  - 使用高保真离线 `MockEchoProvider` 在可控延迟与 60% 故障注入下验证高并发、两级缓存极限加速、熔断切换与单会话锁竞争。

---

## 2. Part I：全真在线 RAGFlow + 真云端 DeepSeek / Qwen 联调实测

### 2.1 Benchmark D1：全真三项目生产闭环（`agentStress → OrderAgent [LIVE RAGFlow] → llmGateWay → LIVE DeepSeek`）

#### 测试拓扑与配置
- **OrderAgent**：启动隔离实例并加载真实 `.env` 中在线 RAGFlow 配置，健康检查确认 `{"status": "ok", "rag_mode": "remote", "catalog_loaded": true, "model_configured": true}`；关闭后台演化（`evolution_interval_seconds=0`）确保对在线 RAGFlow **严格只读**。
- **llmGateWay**：开启虚拟 Key 鉴权（租户 `orderagent-live`）、两级缓存、PII 脱敏、SQLite WAL 账本与 Prometheus；配置 `deepseek-primary`（主，`deepseek-v4-flash`）+ `qwen-backup`（备，`qwen3.8-flash`）。
- **agentStress**：3 个并发 VU 持续 40.24s，混合运行全部 6 大业务与混沌场景，开启白盒 `orderagent_log_dir` 日志关联与 `--fail-on-slo` 门禁。

#### 端到端业务侧实测结果（`agentStress → OrderAgent`）

| KPI 指标 | 实测值 | 门禁阈值 | 状态 |
| :--- | :---: | :---: | :---: |
| 总请求数（成功 / 意外失败） | **`91`**（87 个 `200` + 4 个预期 `409` 并发锁 / `0` 失败） | — | — |
| 意外错误率 / 5xx 错误率 | **`0.00%`** / **`0.00%`** | `<= 5%` / `<= 2%` | **PASS** |
| 跨用户数据泄漏数 | **`0`** | `<= 0` | **PASS** |
| 端到端延迟 P50 / P90 / P95 / P99 | `8.30 ms` / `4,170.36 ms` / **`6,584.50 ms`** / `16,778.11 ms` | `P95 <= 25,000 ms` | **PASS** |
| 整体吞吐量 | `2.26 RPS`（受真实云端 LLM + RAGFlow 往返主导） | — | 正常 |
| 压测机事件循环 P95 抖动 / 内存 | `14.0 ms` / `63.3 MB RSS` | — | 健康无过载 |
| 白盒日志关联率 | **`100.0%`**（88 条服务端追踪记录全匹配） | — | **PASS** |

#### 6 大业务场景分项表现（全部 0 意外错误）

| 场景名称 | 请求数 | 意外错误 | P50 延迟 | P95 延迟 | 实测行为观察 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| `catalog_browse` | 6 | 0 | `7.5 ms` | `12.4 ms` | 本地商品/订单读取极速响应 |
| `admin_evolution_load` | 10 | 0 | `8.8 ms` | `51.2 ms` | 管理端总览 + 只读模拟稳定无异常 |
| `concurrency_chaos` | 20 | 0 | `6.5 ms` | `4,193.8 ms` | 精准触发并校验 4 次预期 `HTTP 409 ChatConflict`，无死锁 |
| `safety_fast_handoff` | 5 | 0 | `96.6 ms` | `3,534.4 ms` | 热安全词触发确定性安全路径与人工交接 |
| `quality_multiturn` | 21 | 0 | `8.2 ms` | **`4,574.9 ms`** | 命中 `fast_selector` (`thinking=disabled`)，RAG + 选择迅速完成 |
| `order_and_return_policy` | 29 | 0 | `8.1 ms` | **`13,563.0 ms`** | 触发深度条款推理 `selector` (`thinking=enabled`)，尾延迟显著抬升 |

#### 白盒 RAGFlow 内部耗时深度拆解（`agentStress` 白盒关联器自动生成）

| 服务端内部阶段 | 触发次数 | P50 耗时 | P95 耗时 | Max 耗时 | 工程诊断结论 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`binding_ms`**（RAGFlow 知识库/助手绑定） | 14 | **`0.01 ms`** | `237.08 ms` | `311.83 ms` | 30s 绑定缓存生效：冷启动 ~312ms，热路径降至 **0.01ms** |
| **`retrieval_ms`**（远端 RAGFlow 混合检索） | 14 | **`597.93 ms`** | `780.50 ms` | `821.67 ms` | 云端 RAGFlow 检索极其稳定（600~820ms 窄幅波动） |
| **`selection_ms`**（经由 `llmGateWay` 规则选择） | 14 | **`609.18 ms`** | **`14,091.98 ms`** | `14,991.10 ms` | **核心发现**：质量排障关闭思考仅 609ms，退货政策开启深度思考达 14s！ |
| **`rag_total_ms`**（RAG 端到端总耗时） | 14 | **`1,365.35 ms`** | `14,882.29 ms` | `15,757.07 ms` | 白盒引擎准确将主瓶颈定位为 `tool_execution`（RAG + 选择工具） |
| **`tool_ms`**（全部业务工具执行） | 21 | `1,133.01 ms` | `14,412.55 ms` | `15,758.37 ms` | 包含订单查询、质保 RAG、人工交接工具 |
| **`client_overhead_ms`**（本机网络+解析开销） | 88 | **`4.29 ms`** | `78.46 ms` | `93.75 ms` | 客户端自身开销微乎其微 |

#### `llmGateWay` 网关侧实时审计数据（Benchmark D1）
- **上游真实调用**：承接 `OrderAgent` 发出的 **54 次真实云端 DeepSeek 调用**（主 Agent 推理 + RAGFlow `RuleSelection`），**`0` 次错误（`0.00%`）**；
- **网关延迟分布**：P50 `904.0 ms` / P95 `6,337.8 ms` / P99 `14,249.9 ms`（完全反映云端模型非思考 vs 深度思考耗时差异）；
- **租户计费与日志**：租户 `orderagent-live` 精确归因 **`329,327` tokens**（Prompt `311,530` + Completion `17,797`），估算真实云端花费 **`$0.103690`**；落盘 54 份脱敏网关日志 + 21 份 Agent 对话日志。

> **深度架构观察（为何 D1 网关缓存命中率为 0% 而 D3 为 97.9%？）**
> 在 D1 中，网关 `TwoTierCache` 正常写入了 54 条 Tier 1 精确缓存条目（`bypasses=0`），但因为 3 个不同用户各自携带独立的 `order_id` 与多轮历史上下文，且 `OrderAgent` 携带 `tools=[...]` 与 `response_format={"type": "json_object"}`，网关**按设计主动禁用 Tier 2 语义缓存以绝对防止工具调用参数或结构化规则 JSON 串台**。这印证了生产 AI 网关的正确治理边界：面向直连 QA / 知识问答的纯文本流量可享受 97%+ 语义缓存暴击，而面向带工具/个性化状态的多轮 Agent 流量则通过 Tier 1 精确缓存保安全、通过限流/熔断/成本账本保稳定。

---

### 2.2 Benchmark D2：真实云端主备熔断切换演练（DeepSeek `OPEN` → 真 Qwen `qwen3.8-flash` 接管 `OrderAgent + RAGFlow`）

#### 演练步骤
1. 在运行中的 `llmGateWay` 上调用管理接口 `POST /admin/circuit-breakers/deepseek-primary/trip`，模拟 DeepSeek 线上宕机（熔断器强制置 `OPEN`）；
2. 清空网关缓存，模拟真实用户登录 `OrderAgent` 发起售后咨询：`「我刚买的蓝牙耳机左耳突然没声音了咋办」`；
3. 验证 `OrderAgent` 经由在线 **RAGFlow** 检索规则后，通过 `llmGateWay` 自动绕开 `OPEN` 的 DeepSeek 并由阿里云 **`qwen3.8-flash`** 完成规则选择与推理。

#### 实测证据

| 验证项 | 实测结果 |
| :--- | :--- |
| `deepseek-primary` 熔断器状态 | **`open`**（调用次数 `0`，被路由器彻底隔离） |
| `qwen-backup` 实际承接表现 | 实际路由至 **`qwen3.8-flash`**，返回 `HTTP 200`，耗时 **`1,561.7 ms`**，`0` 失败 |
| `OrderAgent` 端到端返回 | `HTTP 200 OK`（总耗时 `3,474.7 ms`，含 RAGFlow 检索 + Qwen 选择 + 状态机校验） |
| 返回给用户的真实答复 | **`「您连接的是手机还是电脑？」`**（精确触发质量状态机缺失槽位澄清逻辑！） |
| 恢复演练 | 调用 `POST /admin/circuit-breakers/deepseek-primary/reset` 后立即恢复 `closed` |

> **价值证明**：在不修改 `OrderAgent` 一行代码的前提下，底层主模型故障瞬间由跨厂商备模型（DeepSeek → Alibaba Qwen）无缝顶替，且完整兼容 `OrderAgent` 严格的 RAGFlow JSON 规则选择与状态机证据校验！

---

### 2.3 Benchmark D3：真实云端 DeepSeek SSE 流式缓存 OFF vs ON A/B 实测

#### 压测配置
`agentStress` 以 2 VU 持续 10s 向 `llmGateWay` 发送真实流式 SSE 请求（3 条口语化耳机售后复述 Prompt，后端直连云端真实 `DeepSeek deepseek-v4-flash`），并用 `agentstress compare` 自动生成官方对比报告。

#### 官方 `agentstress compare` 对比战报（Verdict: **`IMPROVED`**，全指标全绿无任何回归）

| 指标 | Real DeepSeek (Cache OFF) | Real DeepSeek (Cache ON) | 绝对变化 | 相对变化 | 判定 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| 10s 完成总请求数 | `21` | **`193`** | `+172` | **`+819.05%`** | **IMPROVED** |
| 实测吞吐量 (`overall_rps`) | `1.92 RPS` | **`19.30 RPS`** | `+17.38 RPS` | **`+907.47%` (10.1x)** | **IMPROVED** |
| 错误率 (`error_rate`) | `0.00%` | `0.00%` | `0.00%` | 持平 | NEUTRAL |
| 端到端延迟 **P50** | `922.78 ms` | **`5.58 ms`** | `-917.20 ms` | **`-99.40%` (165x)** | **IMPROVED** |
| 端到端延迟 **P95** | `1,122.36 ms` | **`7.88 ms`** | `-1,114.49 ms` | **`-99.30%` (142x)** | **IMPROVED** |
| 首字延迟 **TTFT P50** | `226.39 ms` | **`4.94 ms`** | `-221.45 ms` | **`-97.82%`** | **IMPROVED** |
| 首字延迟 **TTFT P95** | `399.38 ms` | **`7.10 ms`** | `-392.28 ms` | **`-98.22%` (56x)** | **IMPROVED** |
| 平均流式吞吐 | `100.16 tok/s` | **`17,712.56 tok/s`** | `+17,612.40` | **`+17,584.80%`** | **IMPROVED** |
| 缓存命中明细 | `0` (关闭) | **65 Exact + 124 Semantic**（仅 4 Miss） | 命中率 **`97.9%`** | 双级协同 | — |
| 实际云端 Token / 总费用 | `2,974` / `` `$0.002465` `` | **`566`** / **`` `$0.000472` ``** | — | — | — |
| **单请求均摊云端成本** | `` `$0.0001174 / req` `` | **`` `$0.00000245 / req` ``** | — | **`-97.92%` (节省 48x)** | **IMPROVED** |

---

## 3. Part II：高吞吐抗压与极端混沌演练（零成本离线可复现基准）

### 3.1 Benchmark A：`agentStress → llmGateWay` 18 RPS 开环缓存 A/B（144 路 SSE）

| 指标 | Cache OFF | Cache ON | 变化幅度 |
| :--- | :---: | :---: | :---: |
| 总请求 / 错误率 | `144` / `0.00%` | `144` / `0.00%` | 零报错 |
| P50 / P95 延迟 | `49.24 ms` / `50.39 ms` | **`4.36 ms` / `5.39 ms`** | **`-91.15%` / `-89.31%`** |
| TTFT P50 / P95 | `47.64 ms` / `48.90 ms` | **`3.79 ms` / `4.82 ms`** | **`-92.04%` / `-90.14%`** |
| 平均流式吞吐 | `1,875.87 tok/s` | **`18,957.95 tok/s`** | **`+910.62%` (10.1x)** |
| 缓存命中率 | `0.0%` | **`97.2%`**（117 Exact + 23 Semantic） | 仅 4 次回源 |
| Token / 估算费用 | `14,702` / `` `$0.013922` `` | **`379` / `` `$0.000355` ``** | **`-97.45%`** |

### 3.2 Benchmark B：`agentStress → llmGateWay` 60% 故障混沌容灾（128 路 SSE）
- **配置**：`configs/gateway_chaos_failover.yaml`（主后端注入 **60% HTTP 502 故障**，`failure_threshold=3`，关闭缓存）；
- **结果**：客户端 `128 / 128` 全部成功（**错误率 `0.00%`**，P50 `18.14 ms` / P95 `19.06 ms` / TTFT P95 `16.90 ms`，**4/4 SLO PASS**）；主节点失败 5/8 后自动熔断为 **`OPEN`**，5 次 SSE 首块前透明切往健康备节点（承接 125 次 / 0 失败），Prometheus 精确输出 `llmgateway_circuit_breaker_state{provider="mock-unstable-primary"} 2`。

### 3.3 Benchmark C：高吞吐三项目闭环（`agentStress → OrderAgent → llmGateWay`，596 业务请求）
- **OrderAgent 侧**：12.12s 内完成 **596 请求**（552 次 `200` + 44 次预期 `409` 并发锁冲突断言），**`0.00%` 意外错误率**，**`49.16 RPS`**，P50 `55.44 ms` / P95 `151.61 ms` / P99 `205.39 ms`，白盒日志关联率 **`100.0%`**，**0 跨用户泄漏**，Diagnostic Grade **B (86/100)**，产出全部 7 类报告与 Chrome Trace；
- **llmGateWay 侧**：承接 `OrderAgent` 发出的 **263 次真实 `ChatDeepSeek` 调用**，**0 错误**，网关 P50 **`0.58 ms`** / P95 `33.70 ms`，Tier 1 Exact 缓存命中 **174 次（命中率 `66.2%`）**，归因 `630,801` tokens（`` `$0.176907` ``），落盘 263 份脱敏网关日志 + 237 份 Agent 追踪日志。

---

## 4. 综合性能结论与优化路线图

1. **已验证的系统级能力**：三项目全链路不仅在离线高吞吐压测下可达 **49+ RPS / 0% 报错**，在真实云端 RAGFlow + DeepSeek + Qwen 生产环境下同样达成 **0.00% 意外错误、0 跨用户泄漏、秒级跨厂商熔断接管**与 **97.9% 语义缓存加速（-99.4% P50 延迟）**。
2. **基于实测白盒数据的下一步精准优化方向**：
   - 针对 D1 发现的 `order_and_return_policy` 因 `thinking=enabled` 导致 P95 达 `13.56s`，可在 `OrderAgent` 中对常规退货规则查询引入**轻量化二分类路由**（仅对边界争议条款开启深度思考），预计可将退货场景 P95 从 13.5s 压缩至 2s 以内；
   - 针对多轮 Agent 携带 `tools` 的场景，可在 `llmGateWay` 后续版本中引入**工具调用前只读 RAG 选择子缓存键**（按 `(dataset_chunk_ids_hash, normalized_issue)` 缓存 `RuleSelection`），把 D1 中 `selection_ms`（609ms ~ 14s）进一步降至亚毫秒级。
