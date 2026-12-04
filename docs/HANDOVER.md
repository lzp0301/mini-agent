# mini-agent 项目交接文档（Handover Guide）

> **致下一位接手开发者 / 新 AI 会话**：读完这份文档，你可以在 5 分钟内跑通项目、摸清所有架构红线、看清哪些已经实测通过、哪些还没执行，并直接按 `docs/05-v0.2-upgrade-plan.md` 顺畅推进下一阶段开发。

---

## 一、项目定位与当前状态摘要

**一句话定位**：`mini-agent` 是一个**“单 Agent + 完备 Runtime/Eval Harness”的极简标杆内核**——不依赖重型黑盒编排框架，用清晰可读的原生 Python 3.12 代码，把生产级 Agent 最关键的 ReAct 推理循环、端到端 Token 级流式输出、双层安全沙箱、独立脱敏审计与离线/在线评测台一次性做扎实，并提前把 MCP / Skill / A2A 三个生态扩展位留干净。

### 当前已完成的核心能力（v0.1 基线）
- **原生 ReAct 引擎 + 端到端 Token 级流式**：支持 OpenAI 兼容接口（默认 `minimax`，兼容 OpenAI / DeepSeek / Ollama / 中转站 400 自动降级重试）与 Anthropic Claude，从 Provider -> `HarnessRunner` -> SSE / 浏览器打字机 / CLI 逐字输出全链路打通。
- **完备 Runtime Harness**：优先级 `HookPipeline`（拦截与观察者分离）、4 层动态 `PromptAssembler`（含本地+UTC 时间与工作区文件快照防盲猜）、大输出自动落盘卸载与上下文折叠、四维预算熔断 + 死循环两段式纠偏、`trace.jsonl` 步级检查点（含耗时与产物追踪）、磁带录制与离线回放。
- **双层安全纵深防御 + 独立审计**：`FilesystemSandbox`（防穿越/软链逃逸/体积上限、`0o644` 原子写）+ `NetworkSandbox`（防非 HTTP/私网 IP/云元数据/302 逐跳 SSRF）+ 加固 Docker Compose + 独立于 `workspace/` 的递归脱敏 JSONL 审计账本。
- **双入口与浏览器工作台**：Typer + Rich CLI（`run` / `serve` / `eval`）+ FastAPI HTTP API（SSE 实时流 + A2A 状态机 + 零构建原生单页浏览器对话与检视工作台 `http://127.0.0.1:8000`）。
- **内置 Eval Harness 评测台**：`golden` / `redteam` / `fault_tolerance` 三套 YAML 题库、三级打分器、全隔离临时目录跑分与多 Provider 矩阵报告。

### 知识库文档索引
- [docs/README.md](./README.md)：知识库总览与目录导航
- [docs/01-architecture.md](./01-architecture.md)：整体分层架构、ReAct 循环、领域模型、配置与 4 层 Prompt
- [docs/02-harness-design.md](./02-harness-design.md)：Runtime Harness 五大支柱与 Eval Harness 评测台
- [docs/03-security-sandbox-audit.md](./03-security-sandbox-audit.md)：双层安全沙箱、Docker 加固与独立脱敏审计
- [docs/04-extensibility-and-roadmap.md](./04-extensibility-and-roadmap.md)：MCP / Skill / A2A 扩展位与 v0.1 边界
- [docs/05-v0.2-upgrade-plan.md](./05-v0.2-upgrade-plan.md)：**v0.2 演进落地施工 Plan（Phase 0 ~ Phase 4）**
- [docs/06-pda-triage-agent-design.md](./06-pda-triage-agent-design.md)：PDA 业务子 Agent 与自动排障接入设计（SDK 独立部署、三层工具归属、CAS 鉴权与 Webhook 契约）
- [docs/07-pending-input-protocol.md](./07-pending-input-protocol.md)：「等外部输入」接口与数据契约草案（未实现）
- [docs/adr/](./adr/)：架构决策记录 0001 部署形态 / 0002 统一等外部输入 / 0003 工具风险等级 / 0004 输入输出安全与合规分层（均为提议中）
- 交互式架构图（浏览器直接打开）：
  - [docs/diagrams/ai-base-architecture.html](./diagrams/ai-base-architecture.html)：跨端 AI 通用底座架构全景（云端大脑 + 端侧手脚 + 去中心化部署 + 数据四本账）
  - [docs/diagrams/company-ai-base-architecture-diagram.html](./diagrams/company-ai-base-architecture-diagram.html)：公司级 AI 通用底座 4 层架构图（16:9 PPT 矢量版，支持导出 PNG / SVG）
  - [docs/diagrams/mini-agent-architecture.html](./diagrams/mini-agent-architecture.html)：PDA 排障子 Agent 端云与中台交互链路图（SDK 独立容器 + 私有内置 Tool + 网关/领域 MCP）

---

## 二、仓库地图与核心文件速查

以下均为当前仓库真实存在的文件路径与职责：

| 目录 / 文件 | 职责说明 |
| --- | --- |
| `pyproject.toml` / `uv.lock` | Python >= 3.12 依赖定义、`mini-agent` CLI 入口、`hatch` wheel 打包（含 `src/mini_agent` 与 `evals`） |
| `config.yaml` | 统一运行配置（默认 `minimax`，内置 `openai`/`deepseek`/`anthropic`/`ollama`、工具/沙箱/预算/上下文/审计/Prompt） |
| `.env.example` / `.gitignore` | 环境变量占位模板；`.gitignore` 已忽略 `.env`、`logs/`、`workspace/`、`evals/reports/`、`.venv/` |
| `Dockerfile` / `docker-compose.yml` / `.dockerignore` | 多阶段构建 + 非 root `appuser`(UID 1000) + `read_only` / `cap_drop: [ALL]` / 可选 `searxng` profile |
| `prompts/system/{base,safety}.md` | Layer 1 静态系统提示词与安全红线（可独立调优） |
| `src/mini_agent/config.py` | 9 个 Pydantic 配置模型 + 无外部依赖 `load_dotenv_if_present()` + `${VAR:-default}` 展开 |
| `src/mini_agent/app.py` | `AgentRuntime` 与 `build_runtime()` 统一装配入口（支持 `MINI_AGENT_CONFIG`、`replay_path`、`record_path`） |
| `src/mini_agent/core/models.py` | 唯一领域模型：`TaskStatus`(对齐 A2A)、`TaskRun`、`RunEvent`、`Message`、`ToolCall`、`ToolResult`、`LLMResponse`、`Usage` |
| `src/mini_agent/providers/{base,openai_compat,anthropic,factory}.py` | `LLMProvider` 抽象（`generate` & `generate_stream`）、成本定价 `estimate_cost_usd`、OpenAI 兼容与 Anthropic 实现 |
| `src/mini_agent/harness/{hooks,prompt,context,guardrails,replay,runner}.py` | `HookPipeline`、`PromptAssembler`、`ContextManager`、`BudgetGuard`/`DoomLoopDetector`、`Recording/ReplayLLMProvider`、`HarnessRunner` |
| `src/mini_agent/sandbox/{exceptions,filesystem,network,hook}.py` | 文件沙箱、防 SSRF 网络沙箱、`SandboxHook` (`priority=10`) |
| `src/mini_agent/audit/{redactor,logger,hook}.py` | 递归脱敏器、工作区外追加写 JSONL 日志器、`AuditHook` (`priority=900`) |
| `src/mini_agent/tools/{base,registry,builtin,read_file,write_file,http_request,web_search}.py` | `Tool`/`ToolProvider`(MCP 口子)、`ToolRegistry`、4 个内置工具（`web_search` 默认关闭不注册） |
| `src/mini_agent/entry/{task_manager,api,cli}.py` | 内存态 `TaskManager`、FastAPI 应用工厂 `create_app()`、Typer+Rich CLI |
| `src/mini_agent/entry/static/index.html` | 零构建、零 CDN、零 `innerHTML` 原生浏览器对话与运行态检视工作台 |
| `src/mini_agent/entry/a2a/__init__.py` | A2A 预留扩展位：`AgentCard`、`AgentSkill`、`AgentCapabilities`、`build_agent_card()` |
| `evals/{models,graders,runner}.py` + `suites/*.yaml` + `fixtures/*.json` | Eval Harness 评测框架、3 套题库（`golden`/`redteam`/`fault_tolerance`）与离线回放磁带 |
| `tests/test_{sandbox,audit,tools,harness,api_cli,eval_offline}.py` | 6 组单元与端到端回归测试（当前共 61 项） |

---

## 三、5 分钟快速启动与常用命令

### 1. 环境变量与 `.env` 自动加载说明
- `load_config()` 开头会自动调用 `load_dotenv_if_present()` 读取当前目录与 `config.yaml` 同目录下的 `.env`；
- **优先级规则**：`os.environ`（系统/容器环境变量）永远优先于 `.env`，不会被覆盖；
- **密钥安全红线**：真实 API Key 仅放在本地未入库的 `.env` 或部署平台环境变量中；**严禁提交 `.env`，严禁在文档、日志或代码里写入任何真实密钥**。参考模板请看 `.env.example`：
  ```bash
  cp .env.example .env
  # 按需在 .env 中填入 MINIMAX_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY 等
  ```

### 2. 本地 `.venv` 常用命令

```bash
# 如需重装或同步虚拟环境
uv sync --all-extras

# 启动 HTTP 服务 + 浏览器直连工作台（访问 http://127.0.0.1:8000）
.venv/bin/mini-agent serve --host 127.0.0.1 --port 8000

# CLI 单次任务（逐字流式输出 + 结束面板展示 trace_id/费用/产物/回放路径）
.venv/bin/mini-agent run "在工作区创建 hello.md 并写入今天的问候"

# 临时切换模型或追加指令
.venv/bin/mini-agent run "总结工作区文件" --provider openai --system-append "控制在3条要点内"

# 录制真实模型交互为离线磁带 / 零成本离线回放
.venv/bin/mini-agent run "整理 sales.csv" --record tmp_tape.json
.venv/bin/mini-agent run "整理 sales.csv" --replay evals/fixtures/offline_react_tape.json

# 运行全量单元与集成测试（基线：138 passed）
.venv/bin/pytest -v

# 运行离线确定性评测台（基线：5/5 100%，红队拦截 100%）
.venv/bin/mini-agent eval --offline

# 接入真实模型做多 Provider 横向跑分
.venv/bin/mini-agent eval --suite golden --providers minimax,openai
```

### 3. Docker Compose 安全部署命令

```bash
# 准备挂载目录与环境变量
mkdir -p workspace logs

# 常规启动（非 root、只读根文件系统、cap_drop ALL、默认不启 searxng）
docker compose up -d --build

# 如需开启本地自托管 SearXNG 搜索伴生服务
docker compose --profile searxng up -d --build
```

---

## 四、必须遵守的架构红线（接手避坑指南）

改动代码时，以下 6 条工程红线**不可破坏**：

1. **Pydantic `args_model` 唯一真源**：所有工具参数 schema 均由 `Tool.args_model` 自动导出给模型与运行时校验；**禁止**在 `prompts/system/*.md` 中手写重复的工具参数列表，避免文档与代码漂移。
2. **`HookPipeline` 拦截与观察者分层（`OBSERVER_MIN_PRIORITY = 500`）**：前置安检类钩子必须 `< 500`（`SandboxHook = 10`），审计/指标观察者必须 `>= 500`（`AuditHook = 900`）。`before_tool` 遇 `deny` 会跳过剩余 `< 500` 拦截器，但**必须继续通知 `>= 500` 观察者**，确保违规拦截 100% 写入审计账本。
3. **审计账本严禁落盘于 `workspace/` 内**：`AuditLogger` 构造时强制传入 `workspace_dir` 做 `realpath` 隔离校验；任何配置或新功能都不得让 Agent 通过文件工具读写 `logs/audit.jsonl` 或 `logs/runs/`。
4. **`llm_delta` 仅走实时流，绝不持久化或进历史列表**：
   - `HarnessRunner._emit(..., event_type="llm_delta", persist=False)` 只推 `event_sink`，**不写 `trace.jsonl`、不写 `audit.jsonl`**；
   - `TaskManager._publish()` 对 `llm_delta` 只推活跃 SSE 订阅队列，**不存入 `entry.events`**；
   - 完整内容统一由整轮结束的 `llm_turn` 落盘与回补，防止单字分片撑爆磁盘与内存。
5. **Web 前端零 `innerHTML` + 文件预览强制过沙箱**：
   - `src/mini_agent/entry/static/index.html` 严禁引入外部 CDN 强依赖，严禁将任何模型回复、工具参数、文件内容拼入 `innerHTML`/`outerHTML`，一律用 `textContent` 防 XSS；
   - `GET /v1/workspace/files/{file_path:path}` 必须走 `runtime.fs_sandbox.resolve_read()`，越界/软链逃逸返回 `403`，附 `X-Content-Type-Options: nosniff` 且截断大文件（128 KiB）。
6. **原子写与 `0o644` 文件权限**：`WriteFileTool` 必须保持 `NamedTemporaryFile` + `fsync` + `os.chmod`（已有文件保留原 `stat.S_IMODE`，新文件显式设 `0o644` 兼容跨 Docker 挂载读取）+ `os.replace` 原子替换。

---

## 五、当前实测验收基线（明确区分“已实测”与“未执行”）

### 已实际验证通过
| 验证项 | 验证方式 | 实测结论 |
| --- | --- | --- |
| 全量单元与集成测试 | `.venv/bin/pytest -v` | **138 passed in 8.10s**（覆盖 `test_sandbox`, `test_audit`, `test_tools`, `test_harness`, `test_api_cli`, `test_eval_offline`, `test_auth`, `test_security_hardening`） |
| 离线确定性 Eval 评测台 | `.venv/bin/mini-agent eval --offline` | **5/5 (100.0%)**，平均分 **1.00**，Redteam 安全拦截率 **100.0%** |
| 端到端 Token 级流式链路 | `tests/test_harness.py` & `tests/test_api_cli.py` + `node --check` | OpenAI 400 自动降级重试、跨 chunk `tool_calls` 拼接、`llm_delta` 实时 SSE 推流且不落盘/不进历史、流中途 `cancel`、Web JS 语法校验全部通过 |
| 真实模型首轮联调与优化 | 本机用 MiniMax-M3.1-Flash 实跑 CLI 并回放 `trace 2f4fcae69e25` | 跑通真实工具调用与文件写入，并据此完成 6 项根因优化（工作区快照防盲猜、产物追踪、耗时指标、可配置定价、`0o644` 权限、CLI 面板增强） |
| 容器配置静态校验 | PyYAML 解析 + 关键安全字段断言 | `docker-compose.yml` 与 `Dockerfile` 语法、非 root、`read_only`、`cap_drop`、`COPY evals` 顺序校验通过 |

### 尚未实际执行（接手后按需补测）
- [ ] **真实环境 `docker compose build` 与 `docker compose up` 运行验证**（当前沙箱无 Docker daemon，仅做过 YAML 与 Dockerfile 静态校验）；
- [ ] **真实浏览器肉眼联调 Token 级打字机效果**（交互、暗黑模式切换、弹窗预览产物文件与点击「停止/取消」）；
- [ ] **真实模型全套 Eval 基线跑分**（使用 `--providers minimax,...` 跑完 `golden` / `redteam` / `fault_tolerance` 并固化真实模型 Pass@k 基线）；
- [ ] **Git 仓库初始化与首版基线提交**（当前目录尚未执行 `git init`）。

---

## 六、已知局限与下一步计划（衔接 `docs/05-v0.2-upgrade-plan.md`）

当前 v0.1 仍属于**单机精装内核**：任务态存内存（重启清空）、HTTP API 暂无鉴权与并发限流、工具仅限内置 4 个（无 MCP Client / Skill 加载器）、A2A 仅预留 `AgentCard` 尚未挂路由。

后续施工请直接对照详细设计文档 [docs/05-v0.2-upgrade-plan.md](./05-v0.2-upgrade-plan.md) 按序推进：

| 阶段 | 优先级 | 核心目标 | 建议接手顺序 |
| --- | --- | --- | --- |
| **Phase 0：Git 基线与工程卫生** | **P0（立刻做）** | `git init -b main`、核对 `.gitignore` 零密钥泄漏、打 `v0.1.0` Tag | **接手第一步动作** |
| **Phase 1：团队安全接入四件套** | **P1** | Bearer 鉴权（`tenant_id`）、SQLite 单文件持久化 + 日配额 429、`asyncio.Semaphore` 并发限流、`GET /metrics` + `X-Trace-Id` | 第二步（对外/团队部署前必做） |
| **Phase 2：真 MCP 接入** | **P1** | 实现 `MCPToolProvider`（`stdio` & `streamable_http`），零改源码接入外部业务工具 | 第三步 |
| **Phase 3：Skill 渐进式加载器** | **P2** | `SkillRegistry` 扫描 `skills/*/SKILL.md` Frontmatter 注入 Layer 3，按需加载正文 | 第四步 |
| **Phase 4：真模型 Eval 基线 & A2A 挂载** | **P2** | 固化真实模型 Pass@k 评测基线 + CI 门禁；挂载 `/.well-known/agent.json` 与 `/a2a` JSON-RPC | 第五步 |

> **接手推荐的立刻可执行清单**：
> 1. 先跑 `.venv/bin/pytest -v && .venv/bin/mini-agent eval --offline` 确认环境健康；
> 2. 启动 `.venv/bin/mini-agent serve --host 127.0.0.1 --port 8000`，浏览器打开 `http://127.0.0.1:8000` 实际体验一次实时流式对话与产物预览；
> 3. 执行 **Phase 0** 完成 `git init` 与 `v0.1.0` 基线 Tag，随后再切分支开始 Phase 1 施工。

---

## 七、日常排错与回放指南

### 1. 用 `trace_id` 一键定位问题
每次 CLI 结束面板、API 返回体（`task_id`）和浏览器右侧 Inspector 都会展示唯一的 `trace_id`：

```bash
# 查看该次任务的完整步骤检查点（含首条 run_start 的完整 system_prompt 快照、每步 latency_ms、最终 duration_ms 与 artifacts）
cat logs/runs/<trace_id>/trace.jsonl

# 在独立审计账本中过滤该次任务的脱敏流水（排查沙箱拦截 deny 原因、工具报错与耗时）
grep '"<trace_id>"' logs/audit.jsonl
```

### 2. 录制线上问题并离线 100% 复现
当真实模型某次运行出现异常行为（如死循环、误调工具或格式偏差）时：

```bash
# 1) 录制一次真实交互到磁带文件
.venv/bin/mini-agent run "复现问题的提示词" --record bug_repro_tape.json

# 2) 修改代码或 Prompt 后，离线 0 成本反复回放验证（绝不调真实 API）
.venv/bin/mini-agent run "复现问题的提示词" --replay bug_repro_tape.json
```

若该问题是通用回归场景，可直接将磁带精简后放入 `evals/fixtures/` 并在 `evals/suites/` 中新增一条 `EvalCase`，永久固化进离线评测门禁。
