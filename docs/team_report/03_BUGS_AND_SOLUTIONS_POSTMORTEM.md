# 03 — 跨三项目全周期 Bug 狩猎与工程复盘手册

> 本手册系统记录了团队在 **`OrderAgent`** 重构与真机验收、**`agentStress`** 压测联调以及 **`llmGateWay`** 多分支集成与三项目全真联动过程中**真实发现并彻底解决的 14 个典型工程缺陷**。每个案例均按「现象 → 根因 → 解决方案 → 回归防护」四步闭环归档。

---

## 1. 缺陷全景分布统计

| 归属项目 / 阶段 | 缺陷数 | 代表性根因类型 | 修复后验证结果 |
| :--- | :---: | :--- | :--- |
| **项目 1：`OrderAgent`**（重构与真机 3 轮验收） | **4** | JSON 选择器鲁棒性、UI 溢出、标点/规则草稿边界 | `960 passed`，Chrome 双端 3 轮全绿 |
| **项目 2：`agentStress`**（协议联调与异步性能） | **4** | 配置漂移、参数类型不兼容、CSRF/Reset 协议差异、Windows TLS 阻塞 | `121 passed, 0 warnings`，实测 0% 报错 |
| **项目 3：`llmGateWay` & 三项目联调** | **6** | 并行分支反射装配漂移、SSE 帧契约、Windows 4KB 管道死锁、缓存 `usage` 对齐 | `129 passed, 0 warnings`，A/B/C & D1/D2/D3 全绿 |
| **总计** | **14** | 全部为**真实运行暴露**，零纸面假设 | **1,210 项单测 + 6 组实测全通过** |

---

## 2. 项目 1：`OrderAgent`（4 例真机与重构缺陷）

### Bug #1 — RAG 规则选择模型输出解析脆弱（`r1`, `5095749`）
- **现象**：部分模型返回结构化规则选择 JSON 时附带多余格式或轻微字段偏差，导致规则解析异常并触发不必要的 `RAG_SELECTION_ERROR` 转人工。
- **根因**：对 `json_mode` 响应与前端状态同步/管理员守卫边界校验过于刚性，缺少容错归一与防御性状态重置。
- **解决方案**：加固 RAG 选择结果解析路径，完善 Web/Admin 路由访问守卫与前端会话状态同步。
- **回归防护**：补充针对性回归用例并纳入 `960` 项自动化测试集。

### Bug #2 — 商城聊天抽屉长文本溢出与退货标点解析边界（`r2`, `156d3b0`）
- **现象**：在真实 Chrome 验收中，长篇售后排查答复撑破聊天抽屉容器导致横向溢出；用户带中文标点的退货咨询触发边界切分偏差；管理后台部分诊断标签表意不清。
- **根因**：前端消息气泡缺少 `overflow-wrap` 约束；退货意图/订单号提取未对中文标点紧邻场景做统一剥离；管理员诊断展示直接暴露偏底层术语。
- **解决方案**：修复聊天抽屉布局与换行样式、统一退货标点清洗边界、增强管理端诊断文案可读性。
- **回归防护**：真实 Chrome 二轮复测通过 + 对应单测全绿。

### Bug #3 — 经验演化后台误对 `EVO-*` 规则再次生成优化草稿（`r3`, `2bb3f16`）
- **现象**：经验进化后台对已演化生成的 `EVO-*` 规则条目再次触发优化草稿建议，同时部分 `json_mode` 输出与弹窗/导出交互存在细微体验瑕疵。
- **根因**：演化候选筛选未排除 `EVO-*` 前缀的已演化衍生规则。
- **解决方案**：在经验演化筛选器中显式过滤 `EVO-*` 避免循环演化草稿，对齐 `json_mode` 输出格式并打磨管理端弹窗与导出体验。
- **回归防护**：真实 Chrome 三轮终验全绿 + 新增回归测试锁死 `EVO-*` 过滤规则。

### Bug #4 — `query_quality_support` 隐式耦合与消息名伪造风险（批 1 重构）
- **现象**：重构前约 570 行单函数将决策逻辑与 IO 混写，内部标记混入用户可见 `clarification_history`，且依赖调用方消息名 `deterministic_quality_safety_query` 判断安全通道。
- **根因**：历史增量打补丁导致状态与展示耦合、安全判断缺乏显式契约约束。
- **解决方案**：拆出无 IO 纯函数状态机 `decide_quality_action(ctx) -> QualityDecision`，独立结构化字段 `support_flags`（兼容读取旧检查点），用受 Schema 与预检约束的显式上下文替代消息名判断。
- **回归防护**：补齐覆盖状态机分支表每一行的表驱动单测。

---

## 3. 项目 2：`agentStress`（4 例压测与协议缺陷）

### Bug #5 — YAML 预设场景名与 `SCENARIO_REGISTRY` 漂移
- **现象**：`presets/orderagent_{chaos_concurrency,mixed_enterprise,step_breakpoint}.yaml` 在启动时校验失败。
- **根因**：并行分支中预设 YAML 使用了早期命名（`concurrency_lock_contention`、`order_return`、`admin_evolution_ops`），与最终注册表命名不一致。
- **解决方案**：全量对齐 5 份预设 YAML 到 `SCENARIO_REGISTRY`，并在 `agentstress validate` 中增加注册表存在性强制校验。
- **回归防护**：CI 单测自动遍历并校验全部预设文件。

### Bug #6 — `QualityMultiturnScenario` 抛出 `TypeError: int() argument ... not 'list'`
- **现象**：执行多轮质保预设时崩溃。
- **根因**：YAML 预设传入的是自定义轮次文本列表 `turns: [str, ...]`，但场景代码固定执行 `int(turns)` 强转。
- **解决方案**：兼容 `turns` 既支持 `list[str]`（逐轮自定义口语话术）也支持 `int`（按内置轮次计数），并支持可选 `message` 覆盖。
- **回归防护**：新增单测覆盖两种入参形态。

### Bug #7 — 首次真实联调 `OrderAgent` 报错率高达 46%（403 / 409 / 422，`a22a4b1`）
- **现象**：`agentStress` 首次压测真实 `OrderAgent` 实例时，大量请求返回 `403`、`409`、`422`。
- **根因**（真实系统暴露的三项隐性协议细节）：
  1. 真实 `OrderAgent` 在已登录后的 **`GET` 路由**同样校验 `X-CSRF-Token`；
  2. `POST /api/reset` 返回 `{"ok": true}` 而非新 `conversation_id`，旧客户端沿用失效 ID 触发预期外 `409`；
  3. 管理员模拟接口 `ADMIN_SIMULATE_CASES` 要求的品类枚举是 `headphones / mice / keyboards` 而非中文或单数形式。
- **解决方案**：在 `OrderAgentClient` 中统一所有已登录请求附带 `X-CSRF-Token`、`/api/reset` 成功后清空本地 `conversation_id`、对齐模拟品类枚举。
- **回归防护**：重测真实 `OrderAgent` 错误率瞬间从 46% 归零至 **`0.00%`（282/282 全绿）**。

### Bug #8 — Windows `httpx.AsyncClient(verify=True)` 导致 294ms 事件循环卡顿（`6465336`）
- **现象**：`test_full_e2e_llm_gateway_sse_streaming_cli_run` 偶发触发 TTFT SLO 失败，`EventLoopMonitor` 精准告警 `max_loop_lag = 294ms`。
- **根因**：Windows 上每次新建 `httpx.AsyncClient(verify=True)` 都会在主事件循环线程中**同步调用 `ssl.create_default_context()` 扫描操作系统证书存储**（单次阻塞 50~100ms，多 VU 并发启动累加近 300ms！）。
- **解决方案**：新增 `adapters/_common.py:resolve_httpx_verify()`，对 `http://` 跳过证书加载，对 `https://` 使用 `@lru_cache(maxsize=1)` 进程级缓存默认 `SSLContext`；随后在 `llmGateWay` 的 `providers/base.py` 中直接复用该最佳实践。
- **回归防护**：压测全套 `121 passed` 稳定通过，事件循环抖动压至 ~14ms。

---

## 4. 项目 3：`llmGateWay` 与三项目全链路联调（6 例关键缺陷）

### Bug #9 — 6 分支合入后反射式装配引发 `RateLimiter` / `ModelRouter` 构造失败（`ad12791`）
- **现象**：`feat/api-and-dashboard` 合入 `main` 后，首次以零 Stub 模式运行 `create_gateway_app(cfg)` 立即报错 `TypeError: RateLimiter.__init__() missing 1 required positional argument: 'auth'`。
- **根因**：独立分支开发期间 `app.py` 用 `_construct_from_candidates` 反射猜测其他分支类名与构造参数，导致与真实合并模块签名漂移。
- **解决方案**：彻底删除反射猜测构造，在 `build_production_runtime()` 中改为**强类型直接导入与显式装配**全部 6 大真实子系统。
- **回归防护**：新增零 Stub 全栈集成测试 [test_gateway_e2e.py](file:///e:/llmGateWay/tests/test_gateway_e2e.py)，永久锁死真实装配链路。

### Bug #10 — `CircuitBreaker.snapshot()` 必填参数缺失（`ad12791`）
- **现象**：调用 `/api/health` 或 `/admin/overview` 抛出 `TypeError: CircuitBreaker.snapshot() missing 1 required positional argument: 'kind'`。
- **根因**：`app.py` 的 `_build_provider_snapshot()` 仅传入 `provider_config=cfg`，而真实 `CircuitBreaker.snapshot()` 要求显式传入 `kind / enabled / priority / weight / ewma_latency_ms`；同时 `CircuitBreakerRegistry.get()` 对未知节点会抛出 `KeyError`。
- **解决方案**：补全全部 5 个参数传递，并为 `_get_breaker()` 增加 `KeyError` 防御保护。
- **回归防护**：`test_gateway_e2e.py` 全量覆盖 `/api/health`、`/admin/overview`、`/metrics` 与熔断 `trip/reset`。

### Bug #11 — `TwoTierCache.store()` 签名与载荷类型不匹配（`ad12791`）
- **现象**：首次真实缓存写入会因缺少必填关键字参数 `provider`、`actual_model` 及传入对象非 `dict` 而失败。
- **根因**：`TwoTierCache.store(request, response_payload: dict, *, provider, actual_model)` 与单元测试 `StubCache.store(req, resp)` 签名存在差异。
- **解决方案**：更新 `_cache_store()` 传入 `provider` 与 `actual_model`，依据签名自动调用 `response.model_dump(mode="json")`，既严格匹配生产 `TwoTierCache` 又保持 `StubCache` 单测向后兼容。
- **回归防护**：`test_production_runtime_exact_semantic_cache_and_sse_replay` 验证真实 Exact + Semantic 写入与命中。

### Bug #12 — 实时 SSE 流式透传漏判 `StreamChunkEvent.sse_line`（`ad12791`）
- **现象**：代码审计发现 `_normalize_sse_bytes()` 仅检查 `.raw` 与 `.data`，而真实 `MockEchoProvider.stream()` 和 `OpenAICompatibleProvider.stream()` 产出的 `StreamChunkEvent` 字段名是 **`sse_line`**，会导致实时流式分片被序列化为 Python 对象 repr 字符串污染 SSE 流！
- **根因**：Provider 分支与 API 分支并行开发时对流式事件对象字段命名未做端到端断言。
- **解决方案**：在 `_normalize_sse_bytes()` 首位提取 `getattr(chunk, "sse_line", ...)`。
- **回归防护**：在 `test_gateway_e2e.py` 中增加未缓存实时 SSE 断言：`assert '"chat.completion.chunk"' in r5.text and "sse_line=" not in r5.text`。

### Bug #13 — Windows 4KB `subprocess.PIPE` 缓冲写满锁死 uvicorn 事件循环
- **现象**：首次跑 Benchmark A 时，前 15 个请求 `47ms` 正常返回，随后剩余 50 个并发请求全部卡死直到精确命中 `30.0s` 客户端超时，退出时还报 `WinError 32: gw.sqlite3` 句柄占用。
- **根因**：Windows 匿名管道缓冲区仅 **4 KB**；压测编排脚本将 `uvicorn` 子进程的 `stdout/stderr` 绑定到无人读取的 `subprocess.PIPE`，约 15 条 access log 写满管道后 OS 内核阻塞 `stderr.write()`，直接锁死整个 asyncio 事件循环；同时调用 uv `.exe` 包装器导致 `terminate()` 未及时结束底层 `python.exe`。
- **解决方案**：压测编排脚本改为直启 `python.exe -m llmgateway.cli serve` 并将子进程输出重定向至独立日志文件。
- **回归防护**：修复后 Benchmark A 即刻恢复 `144/144` 全绿、P50 `4.36 ms`。

### Bug #14 — 缓存命中 SSE 回放缺省 `usage` 导致吞吐统计反向失真（`2a39de2`）
- **现象**：Benchmark A 首次 `agentstress compare` 中，开启缓存后 P50 延迟骤降 `-91%`，但 `avg_tokens_per_second` 反而从 `1,916 tok/s` 跌至 `519 tok/s`（误判为 `REGRESSED`）。
- **根因**：未命中缓存时，`MockEchoProvider` 与 `OpenAICompatibleProvider` 默认在尾帧附带 `usage`（约 70~99 completion tokens）；但 `_build_cached_sse_replay()` 仅在客户端显式传 `stream_options.include_usage=True` 时才附带 `usage`，导致 `agentStress` 在缓存命中时退化为按 2 个 SSE 分片计数低估吞吐。
- **解决方案**：在分支 `fix/cached-sse-usage-replay` 调整逻辑——仅当客户端显式传 `include_usage: false` 时省略，默认回放缓存的 `usage` 以保持与实时流 100% 协议一致。
- **回归防护**：新增显式单测同时断言默认附带 `"usage"` 与显式 `include_usage: False` 抑制 `"usage"`；重跑 Benchmark A 与 D3 后，实测吞吐跃升至 **`18,957.95 tok/s`（+910.62%）** 与 **`17,712.56 tok/s`（+17,584.80%）**，全部指标转为 `IMPROVED`！

*(附：在 Benchmark D2 手动脚本初版中，还修正了 `OrderAgent` 登录路径 `/api/login` 三步 CSRF 握手及响应键名为 `answer` 而非 `reply`，最终完整捕获得到真实 Qwen 备模型返回的中文澄清话术 `「您连接的是手机还是电脑？」`。)*
