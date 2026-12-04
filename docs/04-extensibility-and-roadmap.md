# 04. 扩展位设计与演进路线图

`mini-agent` v0.1 坚持**“口子先留对，功能按需长”**——首期保持核心代码轻巧可读，同时在架构最关键的 3 个边界上预留了标准化扩展接口，后续接入生态无需重构内核。

---

## 一、已预留的 3 个标准扩展位

### 1. MCP 工具生态扩展位（`ToolProvider`）

- **代码位置**：
  - `src/mini_agent/tools/base.py`：`Tool`、`ToolSpec`、`ToolProvider(ABC)`
  - `src/mini_agent/tools/registry.py`：`ToolRegistry.register_provider(provider)`
  - `src/mini_agent/tools/builtin.py`：`BuiltinToolProvider` 与异步工厂 `abuild_default_registry(..., extra_providers=...)`
- **设计思路**：
  - 内置工具遵循 **唯一真源**：每个工具用 Pydantic `args_model` 声明入参，`input_schema` 自动导出 JSON Schema，入参校验与给大模型的工具定义永远一致；
  - 所有工具来源抽象为 `ToolProvider`（只需实现 `async def list_tools() -> list[Tool]`）。
- **如何接入 MCP**：
  1. 新增 `MCPToolProvider(ToolProvider)`，连接外部 MCP Server（stdio / Streamable HTTP），把 MCP 的 `tools/list` 包装成 `Tool` 实例（`source="mcp:<server>"`）；
  2. 在 `app.py` 改用 `await abuild_default_registry(..., extra_providers=[mcp_provider])` 注册即可；
  3. 所有 MCP 工具自动享受 `HookPipeline`（安全审批/审计日志）、`ContextManager`（大输出卸载）和 `DoomLoopDetector`（死循环保护），无需改动 `HarnessRunner`。

---

### 2. Skill 渐进式披露扩展位（`PromptAssembler` Layer 3）

- **代码位置**：`src/mini_agent/harness/prompt.py` 中 `PromptAssembler.assemble(..., skill_catalog=...)`
- **设计思路**：
  - 如果把几十个领域 Skill 的完整指南一次性塞进系统提示词，会严重浪费 Token 并稀释核心指令注意力；
  - 因此 `PromptAssembler` 在 Layer 3 预留了 `## Skill Catalog` 槽位：**只注入极简的 Skill 名称与触发摘要列表**；当模型判断当前任务匹配某个 Skill 时，再按需读取对应 Skill 正文（Progressive Disclosure）。
- **如何落地**：
  1. 新增 `SkillLoader` 扫描 `skills/*/SKILL.md` 的 YAML Frontmatter（仅提取 `name` + `description`）；
  2. 将摘要列表传给 `PromptAssembler.assemble(skill_catalog=...)`；
  3. 提供只读加载工具（或受控目录读取），让模型按需展开完整 SOP。

---

### 3. A2A（Agent-to-Agent）协议扩展位

- **代码位置**：
  - `src/mini_agent/entry/a2a/__init__.py`：`AgentCard`、`AgentSkill`、`AgentCapabilities` 与 `build_agent_card(config, tools)`
  - `src/mini_agent/core/models.py`：`TaskStatus`（已完整对齐 A2A 6 状态，含 `input_required`）
  - `src/mini_agent/entry/task_manager.py`：`TaskManager`
- **当前实现程度（代码核实）**：仅有 `AgentCard` 数据模型与构建函数；**尚无** `/.well-known/agent.json` 路由与 `/a2a` JSON-RPC 入口，现有对外接口为自定义 REST `/v1/tasks`。`input_required` 暂停/恢复同样未实现，见 [ADR-0002](./adr/0002-pending-external-input.md)。
- **如何零侵入接入 A2A**：
  1. **服务发现**：在 `src/mini_agent/entry/api.py` 挂载 `GET /.well-known/agent.json`，直接返回 `build_agent_card(rt.config, rt.tool_registry)`；
  2. **协议适配**：新增 `POST /a2a`（JSON-RPC 2.0），按如下一对一映射委托给现有 `TaskManager`：

| A2A JSON-RPC 方法 | 映射到现有 `TaskManager` 方法 |
| --- | --- |
| `tasks/send` | `await task_manager.submit(prompt, wait=True)` |
| `tasks/sendSubscribe` | `await task_manager.submit(prompt, wait=False)` + `task_manager.subscribe(task_id)`（SSE） |
| `tasks/get` | `task_manager.get(task_id)` |
| `tasks/cancel` | `task_manager.cancel(task_id)` |

---

## 二、客观边界：当前 v0.1 还不包含什么

为了方便团队做技术选型，这里如实列出 v0.1 的刻意取舍与边界：

| 维度 | 当前 v0.1 现状 | 影响与应对建议 |
| --- | --- | --- |
| **任务存储** | `TaskManager` 为纯内存态（`dict`） | 进程重启后历史任务状态丢失（但 `logs/runs/` 与 `logs/audit.jsonl` 文件仍在磁盘）；适合单机/开发/单实例部署 |
| **API 鉴权与多租户** | FastAPI 接口无内置 API Key 鉴权、无租户隔离与请求限流 | 暴露公网前必须在反代/网关层加鉴权与限流，或待 v0.2 补齐 |
| **工具能力边界** | 内置 `read_file`、`write_file`、`http_request` 及可选 `web_search`（默认关闭） | **刻意不内置 Shell/代码执行工具**，避免在无微虚机隔离时引入高危逃逸面 |
| **多轮会话记忆** | 每次 `run` / `POST /v1/tasks` 为独立无状态任务 | 尚未内置跨任务会话历史持久化与长期记忆检索 |
| **离线评测基线** | `mini-agent eval --offline` 验证 Harness 链路与安全拦截 100% 确定性 | 磁带回放不代表真实模型智商，换新模型或改 Prompt 后仍需用 `--providers` 跑在线实测 |

### 部署形态定位：SDK / 标准镜像 + 独立子 Agent（去中心化执行）

为了避免“大一统中心执行服务”带来的故障爆炸半径（A 业务死循环拖垮全公司产线）、多团队发版互卡以及快慢任务超时模型冲突，`mini-agent` 的生产定位是**可嵌入的运行时底座 SDK / 标准基础镜像**，而非全公司共用的单一中心运行时：
- **执行层分散**：各业务子 Agent（如 PDA 排障、门店导购、商品企划）基于 `mini-agent` SDK 独立建仓、独立容器集群部署；子 Agent 私有逻辑直接做成本地内置 `Tool`，互不干扰。
- **管控与真源集中**：安全脱敏、模型路由与预算总闸收口在**模型合规网关**（或底座统一中间件），跨系统共享数据与唯一业务口径收口在 **Layer 2 领域 MCP**。详见 [docs/06-pda-triage-agent-design.md](./06-pda-triage-agent-design.md)。

---

## 三、v0.2 轻量演进路线图（向团队/生产可用底座迈进）

坚持“每个阶段小步快跑、都能独立验收”，不一口气做大而全：

```mermaid
flowchart LR
    V01["v0.1（当前基线）<br/>单 Agent + 完备 Harness<br/>双层沙箱 + 独立审计 + 离线 Eval"] --> P1["v0.2-a 服务化稳固<br/>SQLite/PG 任务持久化<br/>API Bearer 鉴权 + 租户工作区隔离"]
    P1 --> P2["v0.2-b 生态接入<br/>MCPToolProvider 落地<br/>Skill 渐进式加载器"]
    P2 --> P3["v0.2-c 协同与可观测<br/>A2A /.well-known + JSON-RPC<br/>HITL input_required 审批流"]
    P3 --> P4["v0.2-d 工程闭环<br/>CI 自动跑离线/在线 Eval 门禁<br/>OTel 指标与成本看板"]
```

| 阶段 | 核心目标 | 关键改动范围（低侵入） | 验收标准 |
| --- | --- | --- | --- |
| **v0.2-a 服务化稳固** | 重启不丢任务、服务可安全对外暴露 | `TaskStore` 持久化抽象（默认 SQLite，可选 Postgres）；FastAPI 鉴权中间件；按租户/任务隔离 workspace 子目录 | 服务重启后 `GET /v1/tasks/{id}` 可查历史状态；未携带凭证请求返回 401 |
| **v0.2-b 生态接入** | 接通外部工具与领域知识包 | 新增 `MCPToolProvider` 与 `SkillLoader`；在 `config.yaml` 增加 `mcp_servers` 与 `skills` 配置节 | 挂载至少 1 个 MCP Server 与 1 个本地 Skill，且继续受 `SandboxHook`/`AuditHook` 管控 |
| **v0.2-c 协同与 HITL** | 支持被外部 Agent 调用及高危人工审批 | 挂载 `/.well-known/agent.json` 与 `/a2a` JSON-RPC；按 [ADR-0002](./adr/0002-pending-external-input.md) 实现统一「等外部输入」原语（端侧工具 / 端上确认 / OA 审批共用）与 `HarnessRunner.resume`；按 [ADR-0003](./adr/0003-tool-risk-level.md) 给工具加风险等级并在 `before_tool` 强制 | 外部 A2A Client 可发现并订阅任务；进程重启后挂起任务可由 `POST /v1/tasks/{id}/inputs` 唤醒续跑；未登记等级的工具按 `write_high` 处理 |
| **v0.2-d 评测与监控闭环** | 每次迭代可量化、线上性能与成本透明 | GitHub Actions 集成 `pytest` + `mini-agent eval --offline`；接入 OpenTelemetry 导出步级耗时与费用指标 | PR 合并前红队拦截率必须 100%，核心指标接入常规监控看板 |
