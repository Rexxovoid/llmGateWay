# 三项目 Docker 与本机明文 HTTP 一键联调一体化部署：问题复盘、解决方案与操作手册

> **更新日期**：2026-12-24（Asia/Shanghai）
> **覆盖项目**：`llmGateWay`（`:9000`） + `OrderAgent`（`:8000`） + `agentStress`（压测与白盒诊断平台）
> **支持模式**：**模式一：Docker Compose 一键编排**（内网明文 HTTP，免配置 HTTPS）｜**模式二：本机开发纯 HTTP 直连**（无需 Docker，免配置 HTTPS）
> **安全声明**：本文档及配套配置模板、脚本均通过全量脱敏扫描，**零真实 API Key、零 `.env` 凭据泄露、零公网敏感信息**。

---

## 0. 核心结论一览

本次工程改造面向「三大独立仓库合体为开箱即用、免 HTTPS 站点配置的一键联调体系」目标，在保持公网 HTTPS 安全底线与三仓库低耦合架构的前提下，完成 **10 项跨仓库架构/联调问题根治** 以及 **3 项审查与真机 E2E 阶段捕获的回归缺陷闭环**：

- **零 HTTPS 门槛直连**：`OrderAgent` 新增本机与 Docker 内网网关主机白名单（`127.0.0.1`、`localhost`、`::1`、`host.docker.internal`、`llmgateway`），支持明文 `http://` 直连 `llmGateWay`，同时对所有公网域名继续严格强制 `https://`。
- **统一环境与模型对齐**：`llmGateWay` 实现零第三方依赖的原生 `.env` 自动加载（`--env-file` 可选，进程环境变量始终最高优先级），全量对齐 `DEEP_API_KEY` / `QIWEN_API_KEY` / `ORDERAGENT_GATEWAY_KEY` / `LLM_GATEWAY_API_KEY` 与真实线上模型 `deepseek-v4-flash` / `qwen3.8-flash`。
- **双模式一键启动脚本**：在 `e:\llmGateWay\deploy\trilogy\` 交付统一 `compose.trilogy.yaml`、`.env.trilogy.example`、`.gitignore` 与 Windows PowerShell 5.1 严格兼容的 `trilogy.ps1`，支持 `-Mode docker|local` 与 `-Profile mock|live` 自由切换。
- **开箱即用压测预设**：`agentStress` 端口全面对齐 `:9000`，新增 3 套免前置账号的三项目预设（`trilogy_local_smoke.yaml`、`trilogy_gateway_direct.yaml`、`trilogy_docker_smoke.yaml`）及智能 Docker 入口脚本。
- **真机全绿验证**：三仓库静态检查全部 `ruff 0 errors`，单测全绿（`llmGateWay` **139 passed**、`agentStress` **128 passed**、`OrderAgent` **1195 passed**）；本机纯 HTTP 三项目真实联调 `trilogy_local_smoke.yaml`（360 请求，`0.00%` 错误率，P50 `12.1 ms`，SLO PASSED）与 `trilogy_gateway_direct.yaml`（32 路 SSE，`0.00%` 错误率，TTFT P95 `17.9 ms`，`14,908.8 tok/s`，SLO PASSED）全数通过；5 份 Docker Compose 配置全部通过 `docker compose config` 静态校验（`exit 0`）。

---

## 1. 一体化架构与明文 HTTP 通信拓扑

```mermaid
flowchart LR
    subgraph Client["浏览器 / 压测客户端"]
        USER["用户 / 运维浏览器<br/>商城 :8000 / 控制台 :9000/dashboard"]
        AS["agentStress<br/>(Docker profile: stress 或本机 uv run)"]
    end

    subgraph Stack["Docker trilogy-net 内网 / 本机 127.0.0.1 环回（纯 HTTP，无需 HTTPS）"]
        OA["OrderAgent (:8000)<br/>FastAPI + LangGraph + DeepAgents<br/>健康探针: GET /api/health<br/>TrustedHost 允许 orderagent / host.docker.internal"]
        GW["llmGateWay (:9000)<br/>FastAPI Data/Admin Plane<br/>健康探针: GET /api/health<br/>双租户虚拟 Key 隔离"]
    end

    subgraph Upstream["上游模型后端（Mock 零成本 / Live 真云端）"]
        M1["Mock 模式默认:<br/>mock-primary / mock-backup<br/>(configs/gateway_tri_project_demo.yaml)"]
        C1["Live 模式云端:<br/>DeepSeek (DEEP_API_KEY, deepseek-v4-flash)<br/>+ Qwen 备 (QIWEN_API_KEY, qwen3.8-flash)<br/>(configs/gateway_orderagent_deepseek.yaml)"]
    end

    USER -->|HTTP :8000| OA
    USER -->|HTTP :9000/dashboard| GW
    AS -->|trilogy_local_smoke / trilogy_docker_smoke<br/>GET /api/health + /api/catalog| OA
    AS -->|trilogy_gateway_direct<br/>Bearer LLM_GATEWAY_API_KEY=gw-agentstress-demo<br/>tenant: agentstress| GW
    OA -->|ChatDeepSeek 纯 HTTP<br/>http://llmgateway:9000/v1 或 http://127.0.0.1:9000/v1<br/>Bearer ORDERAGENT_GATEWAY_KEY=gw-orderagent-demo<br/>tenant: orderagent| GW
    GW -.->|Profile=mock| M1
    GW -->|Profile=live HTTPS| C1
```

**关键设计原则**：
1. **对内明文 HTTP，对外强制 HTTPS**：容器桥接网络 `trilogy-net` 与本机 `127.0.0.1` 环回走纯 HTTP，免除自签证书与反代维护成本；`llmGateWay` 访问公网 DeepSeek / DashScope 及 `OrderAgent` 直连任意公网域名时依旧强制 TLS/HTTPS。
2. **双租户虚拟 Key 强隔离**：`OrderAgent` 固定使用 `ORDERAGENT_GATEWAY_KEY`（默认 `gw-orderagent-demo` → `tenant: orderagent`），`agentStress` 直连压测固定使用 `LLM_GATEWAY_API_KEY`（默认 `gw-agentstress-demo` → `tenant: agentstress`），避免费用与调用量混账。
3. **默认零成本隔离运行**：Mock 模式自动使用离线 `MockEchoProvider` 及独立临时数据库/日志目录，不消耗云端 Token，也不污染 `e:\orderagent\runtime\` 或远程 RAGFlow 知识库。

---

## 2. 三项目全部问题诊断与精准解决方案

### 2.1 跨三项目架构与联调前识别的 10 大问题

| 编号 | 所属仓库 / 文件 | 识别的问题与根因 | 落地的工程解决方案 | 验收结果 |
| :---: | :--- | :--- | :--- | :--- |
| **P-01** | `OrderAgent`<br/>`src/orderagent/settings.py` | **强制 HTTPS 阻断本地/容器明文网关直连**：`Settings.validate_base_url` 原逻辑为 `if parsed.scheme != "https": raise ...`，导致配置 `http://127.0.0.1:9000/v1` 或 `http://llmgateway:9000/v1` 启动直接报错。 | 引入常量 `LOCAL_HTTP_GATEWAY_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "host.docker.internal", "llmgateway"})`；仅当目标主机属于该白名单时放行 `http://`，所有公网域名仍强制 `https://`，并继续严格拦截内嵌凭据、非法端口、Query、Fragment 与非 `http(s)` 协议。 | `test_deepseek_model.py` 新增单测覆盖 5 个白名单主机与公网拒止；实机 `ChatDeepSeek` 纯 HTTP 调通（125 字符回复，96 tokens）。 |
| **P-02** | `OrderAgent`<br/>`src/orderagent/web.py` | **Docker 容器间调用被 `TrustedHostMiddleware` 拒返 400**：原 `allowed_hosts` 写死为 `["127.0.0.1", "localhost", "[::1]"]`，在 Docker `trilogy-net` 内由 `agentstress` 请求 `http://orderagent:8000`（`Host: orderagent:8000`）必触发 HTTP 400 Invalid host header。 | 定义 `DEFAULT_TRUSTED_HOSTS` 并将 `"orderagent"` 与 `"host.docker.internal"` 纳入默认允许列表，外部未授权 Host（如 `evil.example`）继续返回 400。 | `test_web.py` 实测 `Host: orderagent:8000` 与 `host.docker.internal:8000` 返回 200，`evil.example` 返回 400。 |
| **P-03** | `OrderAgent`<br/>`src/orderagent/integrations/ragflow.py` | **启用远程 RAGFlow 时拒绝本机/Docker 网关地址**：`RagflowKnowledge.__init__` 原先仅放行 `api.deepseek.com` 作为支持 `reasoning_effort` / `thinking` 控制的兼容端点，接入 `llmGateWay` 时在启动阶段抛 `ConfigurationError`。 | 将 `LOCAL_HTTP_GATEWAY_HOSTS` 加入 `RagflowKnowledge.__init__` 允许集合（因 `llmGateWay` 原生完整透传 `reasoning_effort` 与 `extra_body.thinking`），同时仍拒绝未验证的公网地址（如 `https://example.com`）。 | `test_rag_diagnostics.py` 覆盖本机/Docker 网关放行与公网未知域名拒止。 |
| **P-04** | `OrderAgent`<br/>`src/orderagent/settings.py`<br/>`src/orderagent/web.py` | **PowerShell 5.1 本机 Mock 隔离不彻底**：在 Windows PS 5.1 中执行 `$env:VAR = ""` 会直接移除环境变量，导致 `Settings.load()` 回退读取 `e:\orderagent\.env`（携带真实云端 Key/RAGFlow）；同时 `log_dir` 原默认写回 `e:\orderagent\runtime\logs`。 | 在 `Settings.load()` 支持 `ORDERAGENT_ENV_FILE=none`（跳过根目录 `.env`）或指定自定义路径；在 `web.py` 将默认 `log_dir` 派生为 `settings.after_sales_db_path.parent / "logs"`，使覆盖 `AFTER_SALES_DB_PATH` 时聊天库、演化库与日志自动同目录隔离。 | `trilogy.ps1 -Mode local -Profile mock` 自动启用隔离目录 `runtime\trilogy\orderagent_mock\`，零污染生产库与 RAGFlow。 |
| **P-05** | `llmGateWay`<br/>`src/llmgateway/{config,cli}.py`<br/>`.env.example` / `compose.yaml` / `docs/` | **缺少原生 `.env` 加载且文档/配置变量名错位**：原 `llmGateWay` 无法自动读取 `.env`，且 `DESIGN_AND_GUIDE.md` 与 `04_OPERATIONS_AND_DEMO_PLAYBOOK.md` 写成了 `DEEPSEEK_API_KEY` / `QWEN_API_KEY` / `LLMGATEWAY_ORDERAGENT_KEY`，与 YAML 实际读取的 `DEEP_API_KEY` / `QIWEN_API_KEY` / `ORDERAGENT_GATEWAY_KEY` 不一致。 | 零新增外部依赖实现 `parse_env_file` / `load_env_file` / `discover_default_env_files`（支持 UTF-8-SIG BOM、注释、`export ` 前缀、单双引号、`override=False` 保持进程变量最高优先级）；在 `cli.py`（`serve`/`validate`/`configs`）自动加载并支持 `--env-file`；新增 `.env.example`；统一修正 `compose.yaml` 与两份文档的变量名。 | `tests/test_dotenv_and_alignment.py`（10 项全绿），`docker compose config` 退出码 `0`。 |
| **P-06** | `llmGateWay`<br/>`configs/gateway_*.yaml` | **模型白名单与路由未对齐真实线上模型名**：用户本地 `.env` 实际使用 `deepseek-v4-flash` 与 `qwen3.8-flash`，原配置主要面向 `deepseek-chat` / `qwen-plus`，且在 `priority_failover` 下显式请求 Qwen 可能误路由至 `deepseek-primary`。 | 在 `gateway_orderagent_deepseek.yaml` 及 3 套 Mock/Demo 配置同时支持新模型（`deepseek-v4-flash`、`qwen3.8-flash`）与历史别名（`orderagent-default`、`deepseek-chat`、`deepseek-reasoner`、`qwen-plus`），新增 `agentstress-client` 虚拟 Key，并在 `routing.model_routes` 中将 `qwen3.8-flash`/`qwen-plus` 直接指向 `qwen-backup`。 | `uv run llmgateway configs` 4/4 VALID；单测与真机均验证 `deepseek-v4-flash` 正确路由与放行。 |
| **P-07** | `llmGateWay`<br/>`deploy/trilogy/*` | **缺少三项目统一的一键 Docker Compose 编排与本机 Windows 编排器**：三仓库需手工分终端启动、环境变量易漏配、Windows 下子进程接 PIPE 易死锁（4 KB 管道满阻塞事件循环）、进程树关闭易残留占用 8000/9000 端口。 | 新建 `deploy/trilogy/compose.trilogy.yaml`（共享 `trilogy-net`，`llmgateway` 健康门禁 → `orderagent` → 按需 `profiles: ["stress"]` `agentstress`）、`.env.trilogy.example`、`README.md` 与 PS 5.1 严格兼容脚本 `trilogy.ps1`（日志全落盘零 PIPE、PID 树彻底回收、`init-env` 静默脱敏同步密钥）。 | PS 5.1 AST 零错误；本机全流程 `up → status → smoke → down` 端口完全释放；Compose 静态校验 `exit 0`。 |
| **P-08** | `agentStress`<br/>`presets/*.yaml` / `Dockerfile` / `src/agentstress/cli.py` | **默认端口错位（8099 vs 9000）、缺免登录冒烟预设与 Docker 入口不统一**：`llm_gateway_stream.yaml` 原指向 `8099`；既有 OrderAgent 预设需先初始化演示账号文件；原 `Dockerfile` 用 `/tmp/context` 拷贝且缺少通用入口脚本。 | 将 `llm_gateway_stream.yaml` 对齐至 `http://127.0.0.1:9000`；新增 3 套三项目预设（`trilogy_local_smoke.yaml`、`trilogy_gateway_direct.yaml`、`trilogy_docker_smoke.yaml`），OrderAgent 冒烟采用免登录 `catalog_browse`（`/api/health` + `/api/catalog`）；新增 `--credentials-file` CLI 选项；`Dockerfile` 显式 `COPY presets ./presets` 并增加 LF 安全的 `/usr/local/bin/docker-entrypoint.sh`。 | `uv run agentstress presets` 8/8 VALID；`128 passed`；真机 2 套预设全部 `SLO PASSED`。 |
| **P-09** | `llmGateWay`<br/>`deploy/trilogy/.gitignore` | **根目录 `.gitignore` 规则漏保护 `.env.trilogy`**：根目录规则 `*.env` 仅匹配 `.env` 结尾文件名，无法匹配 `.env.trilogy`，存在一键生成真实密钥文件被误提交的风险。 | 新增 `deploy/trilogy/.gitignore`，显式忽略 `.env.trilogy`、`.env.trilogy.*`、`reports/`、`*.log`、`*.pid`，仅放行 `!.env.trilogy.example`。 | 实测 `init-env` 生成的 `.env.trilogy` 被 Git 自动忽略，全仓库密钥扫描 `0` 命中。 |
| **P-10** | `OrderAgent`<br/>并发仓库治理 | **并发外部 Swarm 冲突保护**：联调期间外部 R2 缺陷修复 Swarm（`6379f21d-b65f-4e1a-8dec-da6b526053ec`）同时在 `e:\orderagent` 持有 4 个活跃 worktree 并执行过工作树 `git reset --hard`。 | 立即切换为隔离临时 `git worktree` 基于干净 `origin/codex/structure-v1`（`3c3fa2e`）完成开发、1195 项全量测试与真机 E2E 联调；将 `feat/gateway-http-direct-and-docker-trilogy`（`d04fbd4`）安全推送至远端 `origin`，并用 `git merge-tree --write-tree 7d8b83c d04fbd4` 验证零冲突可合入，不干扰外部 Swarm。 | 零代码覆盖、零 `.env`/`.gitattributes` 污染，随时可一键 `--no-ff` 合入 `codex/structure-v1`。 |

### 2.2 代码审查与真机 E2E 期间捕获并立即修复的 3 项关键 Bug

以下 3 项缺陷均在独立审查（`#14`）与真实 Windows 本机联调（`#21`）中实际拦截并当场提交修复验证，避免带病合入 `main`：

| 编号 | 捕获阶段 & 修复提交 | 问题现象与根因 | 修复方案与回归验证 |
| :---: | :---: | :--- | :--- |
| **Bug-R1** | 审查拦截（`#14`）<br/>修复提交 `589d06b` | **虚拟 Key 撞车导致 `tenant: orderagent` 被覆盖为 `tenant: agentstress`**：`compose.trilogy.yaml`、`.env.trilogy.example`、`trilogy.ps1` 初版将 `LLM_GATEWAY_API_KEY` 默认值也设成了 `gw-orderagent-demo`（与 `ORDERAGENT_GATEWAY_KEY` 完全相同）。因网关配置中 `agentstress-client` 排在 `orderagent` 之后，`build_key_lookup()` 按密钥值建立映射时发生覆盖，导致所有 `OrderAgent` 请求被误记账到 `agentstress` 租户。 | 统一将默认 `LLM_GATEWAY_API_KEY` 改为 `gw-agentstress-demo`（与 `ORDERAGENT_GATEWAY_KEY=gw-orderagent-demo` 严格区隔）。真机实测 `/admin/overview` 准确独立归因：`agentstress`（32 reqs / 29 hits / 0 err）与 `orderagent`（3 reqs / 1 hit / 0 err）。 |
| **Bug-R2** | 审查拦截（`#14`）<br/>修复提交 `589d06b` | **本机 Mock 压测白盒日志路径错位**：`trilogy.ps1 -Mode local -Profile mock -Action smoke -WithStress` 调用 `agentStress` 时未传 `--log-dir`，导致 `correlate_orderagent_logs: true` 默认查找 `e:\orderagent\runtime\logs` 而非本机 Mock 隔离目录。 | 在 `Invoke-SmokeCheck` 中检测本机 Mock 隔离日志目录 `runtime\trilogy\orderagent_mock\logs` 存在时自动追加 `--log-dir`。实测 `trilogy_local_smoke.yaml` 成功完成白盒日志关联 `180/0 (50.0%)`。 |
| **Bug-R3** | 真机 E2E 拦截（`#21`）<br/>修复提交 `ab11a93` | **PowerShell 5.1 管道污染导致 `docker compose` / `agentstress` 退出码误判**：`trilogy.ps1` 的 `Invoke-NativeStream` 直接执行 `& $FilePath @Arguments` 后 `return $LASTEXITCODE`，在 PowerShell 中外部命令的全部 stdout 行会被注入函数返回值管道，与退出码拼成 `object[]`。导致 `if ($code -ne 0)` 在成功时误报失败，而 `if ($code -eq 0)` 在压测全绿时反判失败。 | 改为 `& $FilePath @Arguments | Out-Host` 并显式 `return [int]$LASTEXITCODE`（同时加固 `Invoke-NativeQuiet` 返回 `[int]` 并审计全部辅助函数）。直测验证多行输出返回精确 `System.Int32`（`0` / `42`），本机 E2E 冒烟含压测全绿通过。 |

---

## 3. API Key 与环境变量配置规范（`.env` / `.env.trilogy`）

### 3.1 核心环境变量清单

| 变量名 | 使用方 | Mock 模式默认 | Live 云端模式要求 | 作用与安全说明 |
| :--- | :--- | :--- | :---: | :--- |
| `LLMGATEWAY_CONFIG` | `llmGateWay` / `compose.trilogy.yaml` | `configs/gateway_tri_project_demo.yaml` | `configs/gateway_orderagent_deepseek.yaml` | 网关运行配置（Mock 零成本 vs 真云端主备） |
| `ORDERAGENT_GATEWAY_KEY` | `llmGateWay` + `OrderAgent` | `gw-orderagent-demo` | 建议强随机虚拟 Key | `OrderAgent → llmGateWay` 鉴权虚拟 Key（归属 `tenant: orderagent`） |
| `LLM_GATEWAY_API_KEY` | `llmGateWay` + `agentStress` | `gw-agentstress-demo` | 建议强随机虚拟 Key（须与上项不同） | `agentStress → llmGateWay` 鉴权虚拟 Key（归属 `tenant: agentstress`） |
| `LLMGATEWAY_ADMIN_KEY` | `llmGateWay` | 留空（本机免密面板） | 建议设置强密钥 | 保护 `/admin/*` 熔断操作与统计接口 |
| `DEEP_API_KEY` | `llmGateWay`（Live 上游） | 留空 | **必填** | DeepSeek 官方/兼容上游真实 API Key（严禁入库） |
| `DEEP_MODEL` | `OrderAgent` + `llmGateWay` | `deepseek-v4-flash` | `deepseek-v4-flash`（兼容 `deepseek-chat` 等） | `OrderAgent` 请求模型名，网关自动路由 |
| `QIWEN_API_KEY` | `llmGateWay`（Live 备选）+ `OrderAgent` | 留空 | 推荐填写（启用 Qwen 自动容灾） | 阿里云 DashScope Qwen 上游真实 API Key |
| `QIANWEN` | `OrderAgent` + `llmGateWay` | `qwen3.8-flash` | `qwen3.8-flash`（兼容 `qwen-plus`） | 备选 Qwen 模型名 |
| `RAGFLOW_API_URL` / `RAGFLOW_API_KEY` | `OrderAgent` | 留空（使用本地内置知识库） | 可选（需在线 RAGFlow 时填写） | 远程知识库地址与密钥；留空即本地模式 |
| `ORDERAGENT_DIR` / `AGENTSTRESS_DIR` | `compose.trilogy.yaml` / `trilogy.ps1` | `../../../orderagent`<br/>`../../../fightProfile/agentStress` | 按实际磁盘目录覆盖 | 相对 `deploy/trilogy/` 或绝对路径 |
| `ORDERAGENT_ENV_FILE` | `OrderAgent` | Mock 时脚本自动设 `none` | 留空（加载 `.env`）或指定路径 | 控制 `OrderAgent` 是否加载根目录 `.env` |

### 3.2 一键安全初始化 `.env.trilogy`（零明文回显）

在 `e:\llmGateWay` 根目录执行：

```powershell
cd e:\llmGateWay
.\deploy\trilogy\trilogy.ps1 -Action init-env
```

该命令的行为规范：
1. 基于 `deploy/trilogy/.env.trilogy.example` 以 **UTF-8 无 BOM** 生成受 `deploy/trilogy/.gitignore` 保护的 `deploy/trilogy/.env.trilogy`；
2. 若检测到 `e:\orderagent\.env` 存在，自动静默同步 `DEEP_API_KEY`、`QIWEN_API_KEY`、`RAGFLOW_*`、`LANGFUSE_*` 并将旧键 `DEEP-SEEK` 映射为 `DEEP_MODEL`；
3. **自动排除 `DEEP_BASE_URL`**（避免把直连上游公网地址误写入三项目编排模板导致绕过网关）；
4. **全程零密钥回显到控制台**；如需纯净空模板可加 `-NoSync`，如需覆盖重写可加 `-Force`。

### 3.3 `llmGateWay` 独立运行时的 `.env` 加载优先级

当单独运行 `uv run llmgateway serve` / `validate` / `configs` 时，环境变量优先级从高到低严格为：
1. **当前进程已有环境变量**（`override=False`，永不被 `.env` 覆盖）；
2. **`--env-file <path>` 显式指定文件**（若文件不存在则立即报错退出码 `1`，且永不打印密钥内容）；
3. **自动发现当前工作目录及项目根目录 `.env`**（可由 `.env.example` 复制创建）；
4. **YAML 配置文件内默认值**。

---

## 4. 模式一：Docker Compose 一键编排启动全流程（推荐）

> **前置条件**：
> 1. 启动 **Docker Desktop for Windows** 并等待 Linux Container Engine 就绪（可用 `docker info` 验证返回 `0`）。
> 2. **重要提示（`OrderAgent` 仓库分支）**：截至本次交付，因外部 R2 任务仍在 `e:\orderagent` 活跃，明文 HTTP 与 `TrustedHost` 改造位于已推送的远端分支 `feat/gateway-http-direct-and-docker-trilogy`（`d04fbd4`）。若本地 `e:\orderagent` 尚未合入该分支，请先按第 7 章步骤完成零冲突合入（或将 `ORDERAGENT_DIR` 指向已检出该分支的目录），再执行 Docker 构建。

### 4.1 零成本 Mock 一键体验（无需任何云端 API Key）

```powershell
cd e:\llmGateWay

# 1. 初始化本地编排环境文件（首次执行；纯 Mock 可加 -NoSync）
.\deploy\trilogy\trilogy.ps1 -Action init-env

# 2. 一键构建并拉起 llmgateway (:9000) + orderagent (:8000 -> http://llmgateway:9000/v1)
.\deploy\trilogy\trilogy.ps1 -Mode docker -Profile mock -Action up

# 3. 执行 5 步端到端冒烟（含健康检查、商品目录、/v1/chat/completions 缓存命中）
.\deploy\trilogy\trilogy.ps1 -Mode docker -Profile mock -Action smoke

# 4. 联动 agentStress 容器对 http://orderagent:8000 执行 SLO 自动化压测
.\deploy\trilogy\trilogy.ps1 -Mode docker -Profile mock -Action smoke -WithStress

# 5. 查看容器运行状态与实时日志
.\deploy\trilogy\trilogy.ps1 -Mode docker -Action status
.\deploy\trilogy\trilogy.ps1 -Mode docker -Action logs -Tail 80

# 6. 一键停止并清理容器
.\deploy\trilogy\trilogy.ps1 -Mode docker -Action down
```

### 4.2 切换 Live 真云端模式（DeepSeek 主 + Qwen 备 + 可选 RAGFlow）

确认 `deploy/trilogy/.env.trilogy` 已由 `-Action init-env` 同步好 `DEEP_API_KEY`（及可选 `QIWEN_API_KEY`、`RAGFLOW_*`）后，直接切换 `-Profile live`：

```powershell
cd e:\llmGateWay
.\deploy\trilogy\trilogy.ps1 -Mode docker -Profile live -Action up
.\deploy\trilogy\trilogy.ps1 -Mode docker -Profile live -Action smoke
```

### 4.3 原生 `docker compose` 进阶命令

```powershell
cd e:\llmGateWay

# 直接拉起核心双服务
docker compose -f deploy/trilogy/compose.trilogy.yaml --env-file deploy/trilogy/.env.trilogy up --build -d

# 容器内跑 OrderAgent 压测预设（报告自动持久化至 e:\llmGateWay\runtime\trilogy\reports\）
docker compose -f deploy/trilogy/compose.trilogy.yaml --env-file deploy/trilogy/.env.trilogy --profile stress run --rm agentstress run presets/trilogy_docker_smoke.yaml --fail-on-slo --no-progress

# 容器内直连 llmGateWay 跑 SSE 流式压测（使用独立租户 Key）
docker compose -f deploy/trilogy/compose.trilogy.yaml --env-file deploy/trilogy/.env.trilogy --profile stress run --rm agentstress run presets/trilogy_gateway_direct.yaml --url http://llmgateway:9000 --fail-on-slo --no-progress

# 初始化 OrderAgent 容器内的商城演示账号（用于浏览器登录体验）
docker compose -f deploy/trilogy/compose.trilogy.yaml exec orderagent orderagent-accounts init --apply

# 全部停止清理
docker compose -f deploy/trilogy/compose.trilogy.yaml --profile stress down
```

---

## 5. 模式二：本机开发纯 HTTP 直连启动全流程（无需 Docker、无需 HTTPS）

> **前置条件**：Windows 本机已安装 Python `3.12+` 与 `uv`（各仓库执行过 `uv sync --extra dev`）。

### 5.1 方式 A：使用 `trilogy.ps1 -Mode local` 一键启动与回收（推荐）

```powershell
cd e:\llmGateWay

# 1. 一键拉起本机 llmGateWay (127.0.0.1:9000) + OrderAgent (127.0.0.1:8000 -> http://127.0.0.1:9000/v1)
#    Mock 模式自动启用 ORDERAGENT_ENV_FILE=none 与 runtime\trilogy\orderagent_mock\ 隔离目录
.\deploy\trilogy\trilogy.ps1 -Mode local -Profile mock -Action up

# 2. 巡检进程与 HTTP 健康探针
.\deploy\trilogy\trilogy.ps1 -Mode local -Action status

# 3. 端到端冒烟 + 运行 agentStress OrderAgent 预设 (trilogy_local_smoke.yaml)
.\deploy\trilogy\trilogy.ps1 -Mode local -Profile mock -Action smoke -WithStress

# 4. 运行 agentStress 网关直连 SSE 预设 (trilogy_gateway_direct.yaml)
.\deploy\trilogy\trilogy.ps1 -Mode local -Profile mock -Action smoke -WithStress -StressPreset presets/trilogy_gateway_direct.yaml

# 5. 查看后台日志（所有输出写入 runtime\trilogy\logs\，杜绝 PIPE 阻塞）
.\deploy\trilogy\trilogy.ps1 -Mode local -Action logs -Tail 60

# 6. 彻底清理双服务进程树并释放 9000 / 8000 端口
.\deploy\trilogy\trilogy.ps1 -Mode local -Action down
```

如需在本机切换真云端 DeepSeek / Qwen 模式，运行 `-Action init-env` 后将 `-Profile mock` 替换为 `-Profile live`：

```powershell
.\deploy\trilogy\trilogy.ps1 -Mode local -Profile live -Action up
```

### 5.2 方式 B：三终端手工直连调试（适合单步排障 / 断点调试）

**终端 1 — 启动 `llmGateWay`（`:9000`）**：
```powershell
cd e:\llmGateWay
$env:ORDERAGENT_GATEWAY_KEY = "gw-orderagent-demo"
$env:LLM_GATEWAY_API_KEY = "gw-agentstress-demo"
# Mock 零成本模式：
uv run llmgateway serve --config configs/gateway_tri_project_demo.yaml --port 9000
# 或 Live 真云端模式（会自动读取根目录 .env 或当前进程 DEEP_API_KEY / QIWEN_API_KEY）：
# uv run llmgateway serve --config configs/gateway_orderagent_deepseek.yaml --port 9000
```

**终端 2 — 启动 `OrderAgent`（`:8000`，纯 HTTP 直连 `:9000/v1`）**：
```powershell
cd e:\orderagent
$env:ORDERAGENT_ENV_FILE = "none"   # 仅 Mock 隔离时需要；Live 模式若需读取 .env 中的 RAGFlow 请勿设置
$env:DEEP_BASE_URL = "http://127.0.0.1:9000/v1"
$env:DEEP_API_KEY = "gw-orderagent-demo"
$env:DEEP_MODEL = "deepseek-v4-flash"
uv run orderagent-web --port 8000
```

**终端 3 — 启动 `agentStress` 压测验收**：
```powershell
cd e:\fightProfile\agentStress
$env:LLM_GATEWAY_API_KEY = "gw-agentstress-demo"
uv run agentstress run presets/trilogy_local_smoke.yaml --fail-on-slo
uv run agentstress run presets/trilogy_gateway_direct.yaml --fail-on-slo
```

### 5.3 核心服务端点速查

| 服务 | 访问地址 | 用途 |
| :--- | :--- | :--- |
| **llmGateWay** | `http://127.0.0.1:9000/dashboard` | 实时 KPI、熔断器一键 Trip/Reset、缓存统计与租户成本控制台 |
| **llmGateWay** | `http://127.0.0.1:9000/api/health` | 网关健康探针（`200 ok` / 全熔断 `503 degraded`） |
| **llmGateWay** | `http://127.0.0.1:9000/metrics` | Prometheus 0.0.4 监控指标 |
| **llmGateWay** | `http://127.0.0.1:9000/v1/chat/completions` | OpenAI / DeepSeek 兼容对话与 SSE 流式端点 |
| **OrderAgent** | `http://127.0.0.1:8000/` | 商城前端与智能客服工作台 |
| **OrderAgent** | `http://127.0.0.1:8000/api/health` | 业务健康探针（`storage` / `catalog_loaded` / `model_configured` / `rag_mode`） |
| **OrderAgent** | `http://127.0.0.1:8000/api/catalog` | 379 款商品目录查询接口 |

---

## 6. 全量自动化检查与真机联调实测证据

以下全部数据均由独立 `verifier` 在最终合入代码上实测采集（**零估算、零伪造**）：

### 6.1 自动化静态检查、单元测试与安全审计

| 仓库 / 目标 | 检查命令 | 实测结果 |
| :--- | :--- | :--- |
| **`e:\llmGateWay`**（`main` 合入后） | `uv run ruff check src tests` | **`All checks passed!`**（0 errors） |
| **`e:\llmGateWay`**（`main` 合入后） | `uv run pytest -q` | **`139 passed in 1.80s`**（0 warnings） |
| **`e:\llmGateWay`** | `uv run llmgateway configs` | **`4/4 VALID`** |
| **`e:\llmGateWay`** | PS 5.1 AST 解析（`5.1.19041.6456`）`deploy/trilogy/trilogy.ps1` | **`6975 tokens, 0 errors`** |
| **`e:\fightProfile\agentStress`**（`main` 合入后） | `uv run ruff check src tests` | **`All checks passed!`**（0 errors） |
| **`e:\fightProfile\agentStress`**（`main` 合入后） | `uv run pytest -q` | **`128 passed in 17.92s`**（0 warnings） |
| **`e:\fightProfile\agentStress`** | `uv run agentstress presets` | **`8/8 VALID`** |
| **`e:\orderagent`**（`d04fbd4`） | `uv run ruff check src tests` | **`All checks passed!`**（0 errors） |
| **`e:\orderagent`**（`d04fbd4`） | 定向核心回归（`test_deepseek_model.py` + `test_web.py` + `test_rag_diagnostics.py`） | **`146 passed in 38.37s`**（0 warnings） |
| **`e:\orderagent`**（`d04fbd4`） | 全量回归 `uv run pytest -q` | **`1195 passed, 18 warnings in 295.99s`**（18 条均为上游 `langsmith` 弃用提示） |
| **跨三仓库安全扫描** | 全量 diff 凭据/密钥正则审计与 `.env` 追踪核查 | **0 真实密钥泄露、0 `.env` 文件被 Git 追踪** |

### 6.2 真机本机纯 HTTP 三项目 E2E 联调结果（`trilogy.ps1 -Mode local -Profile mock`）

1. **双服务启动与健康探针**：
   - `llmGateWay`（`http://127.0.0.1:9000`）：`/api/health` 返回 `200`（`providers_healthy=2/2`），`/dashboard` 返回 `200`（`40,082 B`），`/metrics` 返回 `200`。
   - `OrderAgent`（`http://127.0.0.1:8000`，纯 HTTP 指向 `http://127.0.0.1:9000/v1`）：`/api/health` 返回 `200`（`model_configured=true`, `rag_mode=local`, `catalog_loaded=true`），`/api/catalog` 返回 `200`（`379 items`）。
2. **网关 `/v1/chat/completions` 冒烟与精确缓存命中**：
   - 第 1 次调用：HTTP `200`，耗时 **`43 ms`**（`model=deepseek-v4-flash`, `provider=mock-primary`, `cache=miss`）；
   - 第 2 次相同请求：HTTP `200`，耗时 **`8 ms`**（`provider=cache`, `cache=exact_hit`）。
3. **`agentStress` 两套核心预设真机压测结果**：

| 压测预设与 Run ID | 目标与负载模型 | 请求数 / 错率 | 实测吞吐 | 延迟分布（P50 / P95 / P99 / Max） | 专属观测指标 | SLO 门禁 |
| :--- | :--- | :---: | :---: | :---: | :--- | :---: |
| **`presets/trilogy_local_smoke.yaml`**<br/>`run-20261224-083145-03e8c76d` | `http://127.0.0.1:8000`<br/>3 VUs / `12.02s` | **360** (`360/0`)<br/>**`0.00%`** | **`29.95 RPS`** | `12.1 ms` / `32.3 ms` / `115.2 ms` / `124.6 ms` | 白盒日志关联 **`180/0 (50.0%)`**，0 泄漏，0% 5xx | **PASSED** |
| **`presets/trilogy_gateway_direct.yaml`**<br/>`run-20261224-083157-7ab3ed74` | `http://127.0.0.1:9000` SSE<br/>2.0 RPS Poisson / `12.01s`<br/>`deepseek-v4-flash` | **32** (`32/0`)<br/>**`0.00%`** | **`2.66 RPS`**<br/>**`14,908.8 tok/s`** | `5.0 ms` / `20.3 ms` / `27.2 ms` / `30.1 ms` | TTFT **`P50=4.4 ms / P95=17.9 ms`** | **PASSED** |

4. **网关 `/admin/overview` 实时遥测与双租户独立归因**：
   - 压测期间总计承接 `34` 次调用（`0` 错误、`0.0%`），精确缓存 **`30 exact_hits / 4 misses`（命中率 `88.24%`）**，`mock-primary` 上游承接 4 次（`ewma=19.74 ms`，`circuit_state=closed`），网关内部耗时 `P50=0.30 ms / P95=15.21 ms / P99=25.06 ms`，`avg_ttft_ms=1.13 ms`；
   - 租户统计精确隔离：**`agentstress`**（`32 reqs / 29 hits / 0 err`）与 **`orderagent`**（`2 reqs / 1 hit / 0 err`）。
5. **真实 `OrderAgent` LangChain `ChatDeepSeek` 纯 HTTP 贯通验证**：
   - 通过 `Settings.load()`（`ORDERAGENT_ENV_FILE=none`, `DEEP_BASE_URL=http://127.0.0.1:9000/v1`, `DEEP_API_KEY=gw-orderagent-demo`, `DEEP_MODEL=deepseek-v4-flash`）构造 `create_deepseek_model(s).invoke(...)`，经明文 HTTP 成功返回 **125 字符回复**，网关 `/admin/overview` 实时记账于 `tenant: orderagent`（`key_id: orderagent-env`, `provider: mock-primary`, `42.55 ms`, `96 tokens`，`orderagent` 累计提升至 `3 reqs / 0 err`）。
6. **无残留停止验证**：
   - 执行 `trilogy.ps1 -Mode local -Action down` 彻底结束双进程树；TCP 探针确认 **`port_9000_free=True`**、**`port_8000_free=True`**。

### 6.3 Docker Compose 校验状态（诚实区分已执行与待执行）

- **已安装工具**：Docker CLI `v29.7.2`、Docker Compose `v5.4.0`、Docker Desktop（`C:\Users\Administrator\AppData\Local\Programs\DockerDesktop\resources\bin\docker.exe`）。
- **已实际执行并通过（5/5 `exit 0`）**：
  1. `e:\llmGateWay\compose.yaml`
  2. `e:\llmGateWay\deploy\trilogy\compose.trilogy.yaml`（默认配置）
  3. `e:\llmGateWay\deploy\trilogy\compose.trilogy.yaml --env-file deploy/trilogy/.env.trilogy.example --profile stress`（完整解析出 `llmgateway`、`orderagent`、`agentstress` 三服务及双租户独立虚拟 Key）
  4. `e:\fightProfile\agentStress\compose.yaml`
  5. `e:\orderagent\compose.yaml`
- **尚未执行（环境约束如实记录）**：验收执行时本机 Docker Desktop Linux Engine 后台管道未启动（`docker info` 返回 `exit 1`，`dockerDesktopLinuxEngine` pipe 未运行），因此**实机镜像构建与容器拉起（`docker compose up --build -d`）需用户在启动 Docker Desktop 桌面应用后执行**。

---

## 7. 三仓库 Git 交付矩阵与后续收口指南

| 仓库 | 基础分支 | 特性分支与提交 SHA | 合入 / 远端状态 |
| :--- | :---: | :--- | :--- |
| **`e:\llmGateWay`**<br/>`Rexxovoid/llmGateWay` | `main` | `feat/dotenv-and-trilogy-alignment`: `788d7c1`<br/>`feat/trilogy-docker-oneclick-stack`: `2865352` → `589d06b` → `ab11a93`<br/>`docs/trilogy-oneclick-integration-guide`: 本报告与 README 更新 | 已 `--no-ff` 合入 `main`（`6d69312`, `cbe8354`, `acdae35` + 文档合入），由 `verifier` 终审并推送 `origin` |
| **`e:\fightProfile\agentStress`**<br/>`Rexxovoid/agentStress` | `main` | `feat/trilogy-presets-and-docker`: `3753b88` | 已 `--no-ff` 合入 `main`（`e77e02a`），**已推送 `main` 与特性分支至 `origin`** |
| **`e:\orderagent`**<br/>`Rexxovoid/customer-service-AgentV1` | `codex/structure-v1` | `feat/gateway-http-direct-and-docker-trilogy`: `d04fbd4`（基线 `3c3fa2e`） | **特性分支已推送至 `origin`**；因外部 R2 Swarm `6379f21d` 尚有 4 个活跃 worktree 暂未改写 `e:\orderagent` 工作树，已用 `git merge-tree --write-tree 7d8b83c d04fbd4` 验证 **0 冲突** |

**`e:\orderagent` 零冲突合入收口命令**（待外部 R2 任务完成后执行一次即可）：
```powershell
cd e:\orderagent
git checkout codex/structure-v1
git merge --no-ff feat/gateway-http-direct-and-docker-trilogy -m "merge: integrate feat/gateway-http-direct-and-docker-trilogy into codex/structure-v1"
uv run ruff check src tests
uv run pytest -q tests/test_deepseek_model.py tests/test_web.py tests/test_rag_diagnostics.py
git push origin codex/structure-v1
```

---

## 8. 常见问题排查（Troubleshooting）

1. **Docker Desktop 未启动报错**：`trilogy.ps1 -Mode docker -Action up` 会通过 `docker info` 提前检测并给出清晰提示——打开 Docker Desktop 等待左下角引擎变绿后重试，或直接改用 `-Mode local` 零容器启动。
2. **端口 `9000` 或 `8000` 被占用**：先执行 `.\deploy\trilogy\trilogy.ps1 -Mode local -Action down` 清理残留进程树；也可临时指定自定义端口 `-GatewayPort 9010 -OrderAgentPort 8010`。
3. **浏览器登录 `OrderAgent` 商城页面需要账号**：首次使用前在 `e:\orderagent` 运行一次 `uv run orderagent-accounts init --apply`（Docker 下执行 `docker compose -f deploy/trilogy/compose.trilogy.yaml exec orderagent orderagent-accounts init --apply`），演示账号会写入本地 `runtime/auth/demo_credentials.json`。
4. **Live 模式切换回 Mock 后怀疑缓存或旧库残留**：Mock 模式本机运行时状态全部位于 `e:\llmGateWay\runtime\trilogy\`，可安全删除该目录重置状态，绝不影响 `e:\orderagent\runtime\` 正式数据。
5. **查看完整快速命令速查**：请参阅 [`deploy/trilogy/README.md`](../deploy/trilogy/README.md)。
