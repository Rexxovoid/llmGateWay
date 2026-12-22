# AI 客服工程三部曲 — 专家团队交付总报表（Executive Summary）

> **报告日期**：2026-12-22 | **报告版本**：`v1.0`（含离线高吞吐压测 + 真实在线 RAGFlow / DeepSeek / Qwen 全链路联调实测）
> **团队交付仓库**：
> 1. 业务应用层：**`OrderAgent`** — [`Rexxovoid/customer-service-AgentV1`](https://github.com/Rexxovoid/customer-service-AgentV1)（`codex/structure-v1`）
> 2. 质量与压测层：**`agentStress`** — [`Rexxovoid/agentStress`](https://github.com/Rexxovoid/agentStress)（`main` / `v0.1.0`）
> 3. 模型治理层：**`llmGateWay`** — [`Rexxovoid/llmGateWay`](https://github.com/Rexxovoid/llmGateWay)（`main` / `v0.1.0`）

---

## 1. 报表文档目录导航

本套团队总报表拆分为 **5 份专精 Markdown 文档**，分别覆盖总览、架构与功能逻辑、真实三项目联调压测数据、全周期 Bug 复盘及运维复现剧本：

| 编号 | 文档名称 | 核心内容 |
| :---: | :--- | :--- |
| **00** | [`00_EXECUTIVE_SUMMARY.md`](00_EXECUTIVE_SUMMARY.md)（本文档） | 团队组织模式、三项目交付总表、全量实测成绩单与简历成果提炼 |
| **01** | [`01_SYSTEM_ARCHITECTURE_AND_LOGIC.md`](01_SYSTEM_ARCHITECTURE_AND_LOGIC.md) | 三大项目功能矩阵、核心设计权衡、算法与状态机逻辑、跨项目协议契约 |
| **02** | [`02_TRI_PROJECT_LIVE_TEST_REPORT.md`](02_TRI_PROJECT_LIVE_TEST_REPORT.md) | 6 组全真本机 TCP 联调压测报表（含**在线 RAGFlow + 真云端 DeepSeek / Qwen** 白盒实测） |
| **03** | [`03_BUGS_AND_SOLUTIONS_POSTMORTEM.md`](03_BUGS_AND_SOLUTIONS_POSTMORTEM.md) | 全周期真实捕获并闭环修复的 **14 个高价值系统级 Bug** 深度复盘 |
| **04** | [`04_OPERATIONS_AND_DEMO_PLAYBOOK.md`](04_OPERATIONS_AND_DEMO_PLAYBOOK.md) | 三项目一键部署、在线 RAGFlow 联调操作指南、控制台与 3 分钟高光演示剧本 |

---

## 2. 团队编制与多 Agent 协作模式

本项目群采用**「主架构师统筹 + 多专精工程师并行开发 + 真实环境黑/白盒验收」**的企业级协同研发流程：

1. **第一阶段 — `OrderAgent` 结构重构与真机双端闭环验收**：
   - 分 3 批完成核心架构去复杂度改造：质量咨询显式状态机拆分、规则词表收敛与「规则 + 模型」混合架构、大文件纯移动模块化拆分；
   - 启动蜂群协作团队，使用真实 Chrome 同时在**用户商城页**与**管理员经验进化后台**开展 3 轮端到端验收测试与 Defect 修复，将测试基线提升至 **960 项全绿**。
2. **第二阶段 — `agentStress`（6 路隔离 Worktree 并行构建）**：
   - 主架构师冻结 `models.py` / `config.py` / `runner.py` 共享契约后，派遣 6 名专精工程师在独立 `git worktree` 中同步构建异步负载引擎、OrderAgent & SSE 协议适配器、白盒日志关联器、100 分诊断 & Chrome Trace 引擎、DevOps 事件循环监控器、Mock 靶场与 CLI；
   - 全部 `--no-ff` 合入 `main` 并针对真实 `OrderAgent` 跑通联调与性能优化，最终 **121 项全绿、0 警告**，推送 `v0.1.0`。
3. **第三阶段 — `llmGateWay`（6 路隔离 Worktree 并行构建 + 三项目全真联调）**：
   - 冻结 `models.py` / `config.py` 契约后，派遣 6 名专精工程师同步构建路由与熔断限流、两级语义缓存与护栏、真实 OpenAI/DeepSeek 上游与高保真 Mock 引擎、SQLite WAL + Prometheus 可观测性、FastAPI 数据/控制面与零 CDN 暗黑控制台、CLI 与 Docker/CI；
   - 合入后开展**零 Stub 全栈 E2E 集成**、**高吞吐离线混沌压测（Benchmarks A/B/C）**以及连接真实云端 **RAGFlow + DeepSeek (`deepseek-v4-flash`) + Qwen (`qwen3.8-flash`)** 的**生产链路联调实测（Benchmarks D1/D2/D3）**，全部修复并验证通过（**129 项全绿、0 警告**）。

---

## 3. 三项目总体交付成果一览表

| 工程指标 | `OrderAgent`（业务应用层） | `agentStress`（压测诊断层） | `llmGateWay`（AI 网关层） | **三项目合计** |
| :--- | :---: | :---: | :---: | :---: |
| **自动化测试数量** | **960 passed** | **121 passed** | **129 passed** | **1,210 passed** |
| **静态规范（Ruff）** | `0 errors` | `0 errors` | `0 errors` | **全仓 0 错误** |
| **测试警告（Warnings）** | 18（上游依赖弃用提示） | `0 warnings` | `0 warnings` | — |
| **特性 / 修复 / 文档分支** | `codex/structure-v1`（6 次核心提交） | `main` + 10 分支 + `v0.1.0` | `main` + 10 分支 + `v0.1.0` | **20+ 规范分支** |
| **核心能力形态** | Web 商城 + 经验后台 + LangGraph 状态机 + 远程 RAGFlow | Typer CLI + 异步引擎 + HTML/SVG 报告 + Chrome Trace | FastAPI 网关 + 暗黑控制台 + Prometheus + Docker/CI | **完整企业铁三角** |
| **安全与凭据合规** | 无 `.env` / `runtime/` 提交 | 无密钥提交、跨用户 0 泄漏 | 无密钥提交、脱敏日志落盘 | **100% 零泄漏** |

---

## 4. 六组实测基准核心战报（100% 本机真实 TCP 采集）

| 基准编号 | 联调链路与测试目标 | 请求规模 | 错误率 | 核心实测战果 | 门禁结论 |
| :---: | :--- | :---: | :---: | :--- | :---: |
| **D1** | **`agentStress → OrderAgent (LIVE RAGFlow) → llmGateWay → LIVE DeepSeek`**<br/>全真生产链路 6 大场景混合联调 | `91` 业务请求<br/>`54` 次真 DeepSeek 调用 | **`0.00%`** | 白盒完整拆解真实 RAG：`binding P50=0.01ms` / `retrieval P50=597.93ms` / `selection P50=609.18ms` / `rag_total P50=1,365.35ms`；0 跨用户泄漏；真实计费 `329,327` tok (`$0.103690`) | **4/4 SLO PASS** |
| **D2** | **`OrderAgent (LIVE RAGFlow) → llmGateWay` 实时熔断演练**<br/>手动将真 `deepseek-primary` 熔断置 `OPEN` | 实时用户对话 | **`0.00%`** | `OrderAgent` 零感知无感切至真实阿里云 **`qwen3.8-flash`**（`1,561.7ms`, HTTP 200），RAGFlow 证据校验通过并精准追问 `「您连接的是手机还是电脑？」` | **PASS** |
| **D3** | **`agentStress → llmGateWay → LIVE DeepSeek` 真实云端 SSE 缓存 A/B** | `21` (OFF) vs `193` (ON) | **`0.00%`** | 延迟 P50 **`922.78ms → 5.58ms (-99.40%)`**、P95 **`-99.30%`**、TTFT P95 **`-98.22%`**、吞吐 **`+907.47%` (10.1x)**、`tok/s` **`+17,584.80%`**、命中率 **`97.9%`**、单请求成本 **`-97.92%`** | **`IMPROVED`** |
| **A** | **`agentStress → llmGateWay` 高并发 SSE 缓存 OFF vs ON A/B** | `144` vs `144` (18 RPS) | **`0.00%`** | 延迟 P50 **`49.24ms → 4.36ms (-91.15%)`**、P95 **`-89.31%`**、吞吐 **`18,957.95 tok/s (+910.62%)`**、命中率 **`97.2%`** (117 Exact + 23 Semantic)、成本 **`-97.45%`** | **`IMPROVED`** |
| **B** | **`agentStress → llmGateWay` 极端混沌容灾（主后端 60% 502 故障）** | `128` 路实时 SSE | **`0.00%`** | 主节点失败 5/8 自动熔断 **`OPEN`**，5 次 SSE 首块前透明切至备节点（125 次 / 0 失败），P95 仅 **`19.06ms`** | **4/4 SLO PASS** |
| **C** | **`agentStress → OrderAgent → llmGateWay` 高吞吐全链路闭环压测** | `596` 业务请求<br/>`263` 网关调用 | **`0.00%`** | 稳定承载 **`49.16 RPS`**，精准验证 44 次预期 `HTTP 409` 并发锁无死锁；白盒关联率 **`100.0%`**；网关 P50 **`0.58ms`**、Exact 缓存命中率 **`66.2%`** | **4/4 SLO PASS** |

---

## 5. 关键工程发现与简历核心价值

1. **白盒性能归因直接定位真实业务瓶颈**：在 Benchmark D1 连接真实 RAGFlow + DeepSeek 后，`agentStress` 白盒关联器立刻揭示 `quality_multiturn` P95 仅 `4.57s`（使用 `fast_selector` 且 `thinking=disabled`，选择耗时 P50=`609ms`），而 `order_and_return_policy` P95 高达 `13.56s`（触发 `thinking=enabled` 深度推理，`selection_ms` P95=`14.09s`）——同时验证了 `OrderAgent` 30s RAGFlow 绑定缓存将 `binding_ms` 从冷启动 `311.8ms` 压至热路径 **`0.01ms`**。
2. **用实战压测系统性暴露并根除 14 个真实缺陷**：涵盖 Windows 证书库重复加载 294ms 阻塞、Windows 4KB 管道写满锁死 uvicorn、跨分支反射装配契约漂移、SSE 缓存回放 `usage` 缺失导致吞吐误判、真实 `OrderAgent` CSRF/Reset/品类枚举协议差异等（详见 [`03_BUGS_AND_SOLUTIONS_POSTMORTEM.md`](03_BUGS_AND_SOLUTIONS_POSTMORTEM.md)）。
3. **高可信、可复现的企业级作品集**：三项目既支持**断网 30 秒零成本复现**（离线高保真 Mock 引擎），又已实证**真实云端 RAGFlow + DeepSeek + Qwen 全链路生产级跑通**，具备极高的技术纵深与面试说服力。
