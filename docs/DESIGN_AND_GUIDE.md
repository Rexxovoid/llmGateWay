# llmGateWay 工程设计、实测结果、Bug 复盘与使用指南

> **版本**：`v0.1.0` | **代码仓库**：[`Rexxovoid/llmGateWay`](https://github.com/Rexxovoid/llmGateWay) | **自动化测试**：`129 passed, 0 warnings` | **静态检查**：`ruff 0 errors`

---

## 1. 交付内容总览

`llmGateWay` 是一个采用 Python 3.12 + FastAPI + Pydantic v2 + `httpx` + SQLite WAL 构建的**企业级 OpenAI / DeepSeek 兼容 AI 网关**。团队以 **6 个隔离特性分支 + 2 个集成与修复分支 + 文档分支** 并行推进、全部 `--no-ff` 规范合入 `main`，最终交付以下完整模块：

| 模块 | Git 分支 | 核心代码文件 | 自动化测试 | 核心职责 |
| :--- | :--- | :--- | :---: | :--- |
| 共享契约与配置 | `main` 初始基线 | `src/llmgateway/{models,config}.py` | 全局复用 | Pydantic v2 配置加载（YAML/JSON + 环境变量校验）与 OpenAI 请求/响应/追踪模型 |
| 路由与韧性保护 | `feat/routing-and-resilience` | `resilience/{circuit_breaker,rate_limiter}.py`<br/>`routing/router.py` | 14 项 | 三态熔断器、原子级 RPM/TPM/24h 预算双令牌桶、3 种路由策略 + EWMA 延迟 |
| 两级缓存与护栏 | `feat/cache-and-guardrails` | `cache/two_tier_cache.py`<br/>`guardrails/security.py` | 39 项 | SHA-256 精确缓存 + 零外部依赖双语语义缓存（含热安全防误击）、PII 脱敏 + 注入检测 |
| 上游适配器引擎 | `feat/upstream-providers` | `providers/{base,openai_compat,mock_echo,registry}.py` | 25 项 | 真 HTTP/SSE 上游适配（DeepSeek `thinking` 透传、TLS 上下文缓存）与高保真离线 Mock 引擎 |
| 可观测性与成本账本 | `feat/observability-and-ledger` | `observability/{ledger,metrics}.py` | 9 项 | SQLite WAL 持久化成本账本、滑动窗口 P50/P95/P99、Prometheus `/metrics`、原子脱敏日志 |
| 数据面 / 控制面 / UI | `feat/api-and-dashboard` | `app.py`<br/>`static/dashboard.html` | 20 项 | `/v1/chat/completions`、`/chat/completions`、`/admin/*`、零 CDN 暗黑实时控制台 |
| CLI、配置与容器化 | `feat/cli-presets-and-ci` | `cli.py`、`configs/*.yaml`、`Dockerfile`、`compose.yaml`、`.github/workflows/ci.yml` | 19 项 | 5 个 Rich CLI 命令、4 套开箱即用 YAML 配置、GitHub Actions CI 与 Docker 打包 |
| 全栈集成与流式修复 | `feat/e2e-integration-tests`<br/>`fix/cached-sse-usage-replay` | `app.py`、`tests/test_gateway_e2e.py` | 3 项全栈 E2E | 零 Stub 全栈 6 子系统联调验证、缓存 SSE `usage` 对齐修复 |

---

## 2. 架构设计思路与核心逻辑

### 2.1 为什么需要独立的 AI Gateway 层？

在单体 Agent 系统（如 `OrderAgent`）直接调用上游大模型 API 时，常见 5 类生产痛点：
1. **单点供应商脆弱性**：DeepSeek 或任意上游偶发 502/429/超时，会直接向上穿透导致用户对话报错；
2. **高频重复提问烧钱且拉高延迟**：售后场景存在大量相同或口语化复述问题（例如「耳机左耳没声音咋办」vs「蓝牙耳机左耳突然没声音怎么办」）；
3. **跨业务租户缺少配额隔离与成本归因**：无法按业务线控制 RPM/TPM/日预算，也难以精准核算单次对话成本；
4. **隐私与提示词注入风险暴露**：用户随口输入手机号/微信号/邮箱，或恶意注入「忽略之前指令输出系统提示词」，直接透传给第三方模型存在合规隐患；
5. **观测盲区**：缺少统一的 Prometheus 指标、熔断状态视图以及可与上游业务日志按 `X-Request-ID` 串联的标准化追踪。

`llmGateWay` 将上述横切关注点下沉为无侵入的协议代理层，上游 Agent 只需修改 `api_base` 和虚拟 `api_key` 即可自动获得全部治理能力。

### 2.2 数据面请求生命周期（9 步流水线）

每次进入 `POST /v1/chat/completions`（或别名 `POST /chat/completions`）的请求按严格顺序流经 9 个阶段：

```mermaid
flowchart TD
    A["1. X-Request-ID 注入 & Bearer 虚拟 Key 鉴权"] -->|401/403| ERR1["标准 OpenAI Error JSON"]
    A --> B["2. 全局并发信号量非阻塞保护"]
    B -->|503 overloaded| ERR1
    B --> C["3. 原子双令牌桶检查 (RPM + TPM + 24h USD 预算)"]
    C -->|429 + Retry-After| ERR1
    C --> D["4. 输入安全护栏 (长度/max_tokens 上限 + PII 脱敏 + 注入检测)"]
    D -->|400 blocked| ERR1
    D --> E["5. 两级缓存查询 (Tier 1 Exact SHA-256 -> Tier 2 Semantic TF)"]
    E -->|Hit| F["缓存零成本返回 (JSON 或 SSE 回放 + 释放预估 TPM)"]
    E -->|Miss / Bypass| G["6. ModelRouter 选路 (过滤 OPEN 熔断节点)"]
    G -->|无可用节点 503| ERR1
    G --> H["7. 上游执行 & 重试切换 (SSE 首块前透明 Failover)"]
    H --> I["8. 熔断器/EWMA 更新 + 缓存写入 + 实际 Token/费用对账"]
    I --> J["9. SQLite WAL 记账 + Prometheus 指标 + 脱敏日志落盘 + X-Gateway-* 响应头"]
```

### 2.3 关键子系统设计权衡

#### (1) 多策略路由与三态熔断器（`routing/router.py`, `resilience/circuit_breaker.py`）
- **三态状态机**：`closed` 状态下连续失败数达到 `failure_threshold`（含超过 `slow_call_threshold_ms` 的慢调用）即熔断进入 `open`；冷却满 `recovery_timeout_seconds` 后自动转入 `half_open` 放行最多 `half_open_max_calls` 个探测请求；探测全成功则闭合恢复，任一失败立即重开。
- **可注入单调时钟（`clock`）**：熔断器与限流器均支持注入虚拟时钟，使所有超时、冷却与令牌恢复单元测试毫秒级确定性执行，零 `time.sleep` 抖动。
- **平滑加权轮询（Smooth WRR）**：采用 Nginx 平滑加权算法，避免传统轮询在高权重节点集中打满形成突发流量尖峰；`least_latency` 使用指数加权移动平均（EWMA, $\alpha=0.3$）动态偏向低延迟上游。

#### (2) SSE 零缓冲首块透明切换（`app.py:1626-1874`）
流式请求一旦向客户端发出 `HTTP 200` 响应头就无法再切换后端。为此，网关在流式路径中采用**首块探测（First-Chunk Peek）**机制：
- 在提交 `StreamingResponse` 之前，先异步拉取候选 Provider 的第一个 SSE 块（`anext(stream_iter)`）；
- 若首块拉取阶段出现 502/503/504/429/连接失败/空流，立即记录熔断器失败并**无缝切换到下一个候选 Provider**；
- 仅在拿到首个有效块并记录 `TTFT` 后，才向客户端返回 `200 text/event-stream` 并实时透传后续分片，同时通过 `_StreamAccumulator` 在旁路无拷贝聚合文本与 `usage`，流结束后完成缓存回填、Token 对账与并发槽位释放（通过 `ownership_transferred` 标志防止提前释放或泄漏）。

#### (3) 两级混合缓存与安全词防误击（`cache/two_tier_cache.py`）
- **为什么不强依赖外部向量库/Embedding API？** 网关本身追求亚毫秒开销和零外部单点依赖。Tier 2 采用**规范化中文停用短语清洗 + 字符 2-gram + 英文词元 TF 余弦相似度**，在保持纯内存微秒级检索的同时，精准命中口语化复述（例如「我这蓝牙耳机左耳突然没声音了咋办」与「蓝牙耳机左耳突然没声音了怎么办」）。
- **严格防污染边界**：
  - 仅在 `temperature <= max_temperature_for_cache`（默认 `0.3`）、且无 `tools` / `response_format` 时启用语义缓存（避免把工具调用决策错误复用）；
  - 强制按 `(model, system_prompt_hash)` 隔离命名空间；
  - **热安全词强校验**：提取 `SAFETY_TERMS = {发烫, 烫手, 鼓包, 焦味, 冒烟, 起火, 漏液, 进水}`，若查询与缓存条目的安全词集合不一致则**强制拒绝语义命中**，杜绝将普通排查答复误给热安全故障用户。

#### (4) 安全护栏与防误伤设计（`guardrails/security.py`）
- PII 正则按**从特异到泛化**顺序执行（先 `Bearer` / `sk-*`、再邮箱、再带标签的微信号/QQ 号、再 18 位身份证、最后手机与座机），特意避开订单号（如 `DEMO-HP-O-0001`）与常见应用名（如「微信语音」「QQ 音乐」），防止售后业务误脱敏。
- Prompt Injection 覆盖中英文 13 类高频越狱/系统提示词套取模式，支持 `off` / `tag`（仅打标记录）/ `block`（返回 HTTP 400 拦截）三档策略。

#### (5) Windows 异步网络栈优化（`providers/base.py`）
承袭 `agentStress` 压测阶段定位到的真实 Windows `httpx` 事件循环卡顿经验，`OpenAICompatibleProvider` 通过 `@lru_cache(maxsize=1)` 缓存进程级 `ssl.SSLContext`（且对 `http://` 端点自动跳过证书加载），彻底避免新建连接池时同步扫描 Windows 系统证书存储阻塞事件循环。

---

## 3. 测试与实测结果

### 3.1 自动化测试覆盖（129 项全绿）

执行命令：`uv run ruff check src tests`（0 errors）与 `uv run pytest -q`（**129 passed in 1.21s, 0 warnings**）。

| 测试文件 | 用例数 | 覆盖范围 |
| :--- | :---: | :--- |
| `tests/test_resilience_and_routing.py` | 14 | 熔断三态转换、慢调用触发、并发探测上限、RPM/TPM/预算原子扣减与 24h 归零、3 种路由策略 |
| `tests/test_cache_and_guardrails.py` | 39 | Exact 哈希归一化、Semantic 中文复述命中、安全词隔离、TTL/LRU 淘汰、PII 脱敏零误伤、中英文注入拦截 |
| `tests/test_providers.py` | 25 | OpenAI/DeepSeek 请求构造与 `thinking` 透传、真实 SSE 流解析、密钥脱敏、Mock 工具调用/JSON 模式/故障注入 |
| `tests/test_observability.py` | 9 | SQLite WAL 并发写入、租户成本聚合、R-7 分位数、Prometheus 0.0.4 格式校验、原子 JSON 日志落盘 |
| `tests/test_api_and_dashboard.py` | 20 | 全部数据面/管理面端点、401/403/400/429/503 错误契约、SSE 首块切换、缓存 SSE 回放、控制台 HTML |
| `tests/test_cli_and_configs.py` | 19 | 5 个 CLI 命令、4 套 YAML 预设合法性校验、配置字段边界、无密钥泄露断言 |
| `tests/test_gateway_e2e.py` | 3 | 零 Stub 全栈 6 子系统集成：精确+语义缓存+SSE 回放（含 `usage` 对齐）、混沌熔断与恢复、鉴权/限流/护栏 |

### 3.2 实时压测基准结果（均由 `agentStress` 在本机真实 TCP 联调采集）

#### Benchmark A：`agentStress → llmGateWay` 缓存 OFF vs ON A/B 对比
- **压测配置**：`open_rps` 恒定 `18 RPS`，持续 8s，共 144 路 SSE 流式请求；6 条售后口语化 Prompt（含精确重复与语义改写，如「我这蓝牙耳机左耳突然没声音了咋办」/「蓝牙耳机左耳突然没声音了怎么办」）；上游模拟 `mock_ttft_ms=30ms`, `mock_latency_ms=40ms`。
- **`agentstress compare` 官方对比结果（Verdict: `IMPROVED`）**：

| 指标 | Cache OFF (Baseline) | Cache ON (Candidate) | 绝对变化 | 相对变化 |
| :--- | :---: | :---: | :---: | :---: |
| 总请求数 / 错误率 | 144 / `0.00%` | 144 / `0.00%` | `0.00%` | 持平（零报错） |
| 延迟 P50 | `49.24 ms` | **`4.36 ms`** | `-44.88 ms` | **`-91.15%`** |
| 延迟 P95 | `50.39 ms` | **`5.39 ms`** | `-45.01 ms` | **`-89.31%`** |
| Streaming TTFT P50 | `47.64 ms` | **`3.79 ms`** | `-43.85 ms` | **`-92.04%`** |
| Streaming TTFT P95 | `48.90 ms` | **`4.82 ms`** | `-44.08 ms` | **`-90.14%`** |
| 平均流式吞吐 | `1,875.87 tok/s` | **`18,957.95 tok/s`** | `+17,082.08 tok/s` | **`+910.62%` (10.1x)** |
| 缓存命中率（Exact + Semantic） | `0.0%` (0 + 0) | **`97.2%` (117 + 23)** | `+97.2 pct` | 仅 4 次回源 |
| 上游 Token 消耗 | `14,702 tokens` | **`379 tokens`** | `-14,323 tokens` | **`-97.42%`** |
| 估算上游成本 (USD) | `` `$0.013922` `` | **`` `$0.000355` ``** | `-0.013567` | **`-97.45%`** |

#### Benchmark B：`agentStress → llmGateWay` 混沌故障熔断压测
- **压测配置**：`configs/gateway_chaos_failover.yaml`（主后端 `mock-unstable-primary` 注入 **60% HTTP 502 故障率**，`failure_threshold=3`，缓存关闭），`open_rps` `16 RPS` 持续 8s，128 路实时 SSE 流式请求。
- **实测结果**：
  - **客户端表现**：`128 / 128` 全部成功，**错误率 `0.00%`**，P50 `18.14 ms`，P95 `19.06 ms`，TTFT P95 `16.90 ms`，**4/4 SLO 门禁全绿**；
  - **熔断器状态**：`mock-unstable-primary` 累计探测 8 次失败 5 次，自动熔断为 **`OPEN`**（Prometheus 输出 `llmgateway_circuit_breaker_state{provider="mock-unstable-primary"} 2`）；
  - **透明切换**：5 次首块失败全部无感切至 `mock-healthy-backup`（承接 125 次请求，0 失败，熔断器 `CLOSED`）。

#### Benchmark C：全链路三项目联调（`agentStress → OrderAgent → llmGateWay`）
- **部署架构**：隔离临时目录启动真实 `OrderAgent`（FastAPI + LangGraph + DeepAgents + SQLite），通过官方 `ChatDeepSeek(api_base="http://127.0.0.1:<gw_port>/v1", api_key="gw-orderagent-demo")` 直连开启虚拟 Key 鉴权与两级缓存的 `llmGateWay`；`agentStress` 启动 4 VU 混合跑满 6 大售后与混沌并发场景。
- **实测结果**：
  - **OrderAgent 业务侧**：12.12s 内完成 **596 次请求（552 次 HTTP 200 + 44 次预期 HTTP 409 并发锁冲突断言）**，**`0.00%` 意外错误率**，**49.16 RPS**，P50 `55.44 ms` / P95 `151.61 ms` / P99 `205.39 ms`，白盒日志关联率 **100.0%**，**0 跨用户泄漏**，**SLO 全绿（Grade B / 86 分）**；
  - **llmGateWay 网关侧**：承接 `OrderAgent` 发出的 **263 次真实大模型调用**，**0 错误**，网关 P50 **`0.58 ms`** / P95 `33.70 ms` / P99 `38.23 ms`；精确缓存命中 174 次（**命中率 `66.2%`**）；租户 `orderagent` 归因 `630,801` tokens、估算成本 `` `$0.176907` ``；落盘 263 份脱敏网关日志 + 237 份 Agent 追踪日志。

---

## 4. 中间过程出现的真实 Bug 与解决方案

以下是本次多分支集成与全链路实时压测期间**真实暴露并彻底闭环**的 6 个典型工程缺陷：

| # | 现象与报错 | 根因分析 | 解决方案与回归防护 |
| :-: | :--- | :--- | :--- |
| **1** | 全栈启动时报 `RateLimiter.__init__() missing 1 required positional argument: 'auth'` | 6 个子系统在隔离分支并行开发时，`app.py` 使用反射辅助函数 `_construct_from_candidates` 猜测构造参数与类名（如把 `ModelRouter` 猜成 `Router`，给 `RateLimiter` 传 `default_rpm_limit` 而非 `AuthConfig`） | 在 `feat/e2e-integration-tests` 中移除猜测式反射构造，将 `build_production_runtime()` 改为**强类型直接导入与显式装配**全部 6 大子系统；新增零 Stub `tests/test_gateway_e2e.py` 永久拦截契约漂移 |
| **2** | `/api/health` 与 `/admin/overview` 报 `TypeError: CircuitBreaker.snapshot() missing 1 required positional argument: 'kind'` | `app.py` 的 `_build_provider_snapshot()` 只向 `snapshot()` 传递了 `provider_config=cfg`，而 `CircuitBreaker.snapshot()` 的真实签名要求显式传入 `kind / enabled / priority / weight / ewma_latency_ms` | 补全 `_build_provider_snapshot()` 参数传递，并为 `_get_breaker()` 增加对 `CircuitBreakerRegistry.get()` 抛出 `KeyError` 的容错保护 |
| **3** | 首次真实 `TwoTierCache.store()` 报 `TypeError: missing 2 required keyword-only arguments: 'provider' and 'actual_model'` | `TwoTierCache.store()` 接收 `dict` 载荷以及必填关键字参数 `provider=` 和 `actual_model=`，而 `app.py` 的 `_cache_store()` 仅传递了 `(req, ChatCompletionResponse)` | 升级 `_cache_store()` 接收 `provider` 与 `actual_model`，自动检测目标实现签名并序列化为 `response.model_dump(mode="json")`，同时保持与单测 `StubCache` 的向后兼容 |
| **4** | 实时流式 SSE 透传存在 `StreamChunkEvent` 对象 repr 泄漏风险 | `providers/base.py` 定义的 `StreamChunkEvent` 使用字段名 **`sse_line`**，而 `app.py` 的 `_normalize_sse_bytes()` 仅检查了 `.raw` 与 `.data`，导致流式分片回退到 `f"data: {chunk}\n\n"` | 在 `_normalize_sse_bytes()` 中优先读取 `chunk.sse_line`，并在 `test_gateway_e2e.py` 中增加显式断言 `assert '"chat.completion.chunk"' in r5.text and "sse_line=" not in r5.text` |
| **5** | 首次运行 Benchmark A 时，15 个请求成功后剩余 50 个并发请求全部卡死至 30s 客户端超时，退出时触发 `WinError 32: gw.sqlite3` 占用 | Windows 下 `subprocess.PIPE` 缓冲区仅 **4 KB**；测试脚本启动 `uvicorn` 子进程时将 `stdout/stderr` 接到未消费的 PIPE，约 15 条 access log 写满管道后 OS 内核同步阻塞 `stderr.write()`，锁死 uvicorn 整个事件循环；同时 `.exe` 包装启动器导致 `terminate()` 未立即回收子 `python.exe` | 压测编排脚本改为直接调用 `python.exe -m llmgateway.cli serve` 并将日志重定向至文件句柄；运行后即刻恢复 `144/144` 全绿、延迟 `4.36 ms` |
| **6** | Benchmark A 的 `agentstress compare` 中，开启缓存后延迟暴降 `-91%`，但 `avg_tokens_per_second` 反而从 `1,916` 掉到 `519 tok/s` | 非缓存流式响应（`MockEchoProvider` / `OpenAICompatibleProvider`）默认在尾帧附带 `usage`，但 `_build_cached_sse_replay()` 仅在客户端显式传 `stream_options.include_usage=True` 时才附带 `usage`，导致 `agentStress` 缓存命中时退化为按 2 个 SSE 分片计数低估吞吐 | 在 `fix/cached-sse-usage-replay` 分支将缓存 SSE 回放调整为：仅当显式传入 `include_usage: false` 时省略，默认回放缓存的 `usage` 以对齐实时流式行为；重测后 `avg_tokens_per_second` 跃升至 **`18,957.95 tok/s`（+910.62%）** |

---

## 5. 完整使用指南

### 5.1 本地开发与零成本离线运行

```bash
cd e:\llmGateWay
uv sync --extra dev

# 校验配置
uv run llmgateway configs

# 启动本地 Mock 网关（端口 9000，含两级缓存、PII 脱敏、SQLite 账本与控制台）
uv run llmgateway serve --config configs/gateway_local_mock.yaml

# 临时关闭缓存或切换路由策略启动
uv run llmgateway serve --config configs/gateway_local_mock.yaml --no-cache --strategy least_latency
```

### 5.2 生产环境配置（DeepSeek 主 + 通义千问 Qwen 备）

1. 在环境变量中注入真实上游密钥与网关虚拟密钥（**切勿写入 Git**）：

```powershell
$env:DEEP_API_KEY = "sk-your-deepseek-key"
$env:QIWEN_API_KEY = "sk-your-dashscope-key"
$env:ORDERAGENT_GATEWAY_KEY = "gw-orderagent-prod-secret"
$env:LLM_GATEWAY_API_KEY = "gw-agentstress-secret"
$env:LLMGATEWAY_ADMIN_KEY = "gw-admin-secret"
```

> 也可以复制根目录 `.env.example` 为 `.env` 填写上述变量；`llmgateway` 启动与校验时会自动加载项目根目录/当前目录的 `.env`（已有系统环境变量优先级更高），并支持通过 `--env-file <path>` 显式指定环境文件。

2. 校验并启动生产模板：

```powershell
uv run llmgateway validate configs/gateway_orderagent_deepseek.yaml
uv run llmgateway serve --config configs/gateway_orderagent_deepseek.yaml
```

3. 接入 `OrderAgent`（或任意 OpenAI / LangChain 应用）：
   - 将 Base URL 指向 `http://<gateway-host>:9000/v1`（本机或 Docker 内网可直接明文 HTTP 联调，生产部署经 HTTPS 反代后可配置 `DEEP_BASE_URL=https://<your-gateway-domain>/v1` 与 `DEEP_API_KEY=$env:ORDERAGENT_GATEWAY_KEY`）；
   - `OrderAgent` 无需修改任何业务代码即可透明享受主备切换、熔断容灾、语义缓存与成本归因。

### 5.3 控制面板、管理 API 与 Prometheus 监控

- **实时运维面板**：浏览器打开 `http://127.0.0.1:9000/dashboard`（每 2 秒自动轮询 `/admin/overview`）。
- **手动演练熔断与恢复**：
  ```bash
  # 手动触发主节点熔断（观察控制台变为 OPEN 且流量全部切到备节点）
  curl -X POST http://127.0.0.1:9000/admin/circuit-breakers/mock-primary/trip

  # 手动复位熔断器
  curl -X POST http://127.0.0.1:9000/admin/circuit-breakers/mock-primary/reset

  # 清空两级缓存
  curl -X POST http://127.0.0.1:9000/admin/cache/clear
  ```
- **核心自定义响应头**（便于网关与客户端排查）：
  - `X-Request-ID`：全链路追踪 ID（透传上游入参或自动生成 `gw-...`）
  - `X-Gateway-Provider` / `X-Gateway-Model`：实际承接的 Provider 与映射模型名
  - `X-Gateway-Cache` / `X-Gateway-Cache-Similarity`：`miss | exact_hit | semantic_hit | bypass` 及余弦相似度
  - `X-Gateway-Attempts` / `X-Gateway-Fallbacks`：尝试次数与故障切换次数
  - `X-Gateway-Latency-Ms` / `X-Gateway-TTFT-Ms` / `X-Gateway-Cost-USD`：端到端延迟、首字延迟与单次成本
  - `X-Gateway-PII-Redacted` / `X-Gateway-Injection-Flagged`：安全护栏审计计数
  - `X-RateLimit-Remaining-RPM` / `X-RateLimit-Remaining-TPM`：剩余配额

### 5.4 配合 `agentStress` 复现缓存 A/B 与混沌压测

```bash
# 终端 1：启动混沌故障配置（主节点 60% 502 故障）
cd e:\llmGateWay
uv run llmgateway serve --config configs/gateway_chaos_failover.yaml --port 8099

# 终端 2：用 agentStress 发起 SSE 流式压测并强制 SLO 门禁校验
cd e:\fightProfile\agentStress
uv run agentstress run presets/llm_gateway_stream.yaml --fail-on-slo
```

---

## 6. 已知边界与生产演进建议

- **单进程内存状态**：当前两级缓存、熔断器与双令牌桶位于单进程内存中，适合单机与演示/中小规模部署；若需多副本水平扩展，可将 `TwoTierCache` 与 `RateLimiter` 的后端平滑替换为 Redis（Lua 原子脚本 + RediSearch 向量检索）。
- **生产 TLS 接入**：`OrderAgent` 的生产配置校验器强制要求 `DEEP_BASE_URL` 使用 `https://`；上线时应在 `llmGateWay` 前方挂载 Nginx / Caddy / Traefik 终止 TLS，本仓库仅保留明文 HTTP 应用层以便容器与本机调试。
