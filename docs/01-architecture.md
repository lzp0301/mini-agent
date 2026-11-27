# 01. 整体架构与核心模块设计

这篇文档用大白话讲清楚 `mini-agent` 从收到一条用户指令，到最终吐出答案并留下完整轨迹，中间到底经过了哪些层、每个模块各自管什么。

---

## 一、总体分层架构

整个项目遵循**“薄入口 + 清晰装配 + 强内核 + 硬隔离”**的分层思想：入口层只管协议转换和展示，不写任何 Agent 推理逻辑；所有能力通过 `src/mini_agent/app.py` 的 `build_runtime()` 一次性装配完毕。

```mermaid
flowchart TD
    subgraph Entry["入口层 src/mini_agent/entry/"]
        CLI["CLI (cli.py)<br/>Typer + Rich"]
        API["HTTP API (api.py)<br/>FastAPI + SSE"]
        A2A["A2A 扩展位 (a2a/__init__.py)<br/>AgentCard 模型"]
        TM["TaskManager (task_manager.py)<br/>A2A 状态机 + 事件分发 + 取消"]
        API --> TM
    end

    APP["运行时装配层 src/mini_agent/app.py<br/>AgentRuntime + build_runtime()"]
    CLI --> APP
    TM --> APP

    subgraph Harness["Runtime Harness 内核 src/mini_agent/harness/"]
        RUNNER["HarnessRunner (runner.py)<br/>ReAct 循环 + trace.jsonl 检查点"]
        PROMPT["PromptAssembler (prompt.py)<br/>4 层动态提示词"]
        CTX["ContextManager (context.py)<br/>大输出卸载 + 历史折叠"]
        GUARD["Guardrails (guardrails.py)<br/>四维预算 + 死循环检测"]
        HOOKS["HookPipeline (hooks.py)<br/>按 priority 调度生命周期钩子"]
        REPLAY["Recording / Replay (replay.py)<br/>磁带录制与离线回放"]
        RUNNER --> PROMPT
        RUNNER --> CTX
        RUNNER --> GUARD
        RUNNER --> HOOKS
    end

    APP --> RUNNER

    subgraph Base["能力与安全底座"]
        PROV["Providers (providers/)<br/>OpenAI 兼容 / Anthropic / 定价"]
        TOOLS["Tools (tools/)<br/>ToolRegistry + read/write/http/web_search"]
        SBX["Sandbox (sandbox/)<br/>FilesystemSandbox + NetworkSandbox<br/>SandboxHook (priority=10)"]
        AUD["Audit (audit/)<br/>Redactor + AuditLogger<br/>AuditHook (priority=900)"]
    end

    RUNNER --> PROV
    RUNNER --> TOOLS
    HOOKS --> SBX
    HOOKS --> AUD
    PROV -.可包装.-> REPLAY
```

---

## 二、ReAct 原生 Tool Calling 循环

`HarnessRunner`（`src/mini_agent/harness/runner.py`）没有套任何复杂的状态图框架，而是用最直观的 **ReAct 异步循环** 驱动大模型自主决策：

```mermaid
sequenceDiagram
    participant Caller as 调用方 (CLI / TaskManager)
    participant Runner as HarnessRunner
    participant Hooks as HookPipeline<br/>(Sandbox=10, Audit=900)
    participant LLM as LLMProvider
    participant Tool as ToolRegistry / Tool

    Caller->>Runner: run(user_prompt, cancel_event, event_sink)
    Runner->>Runner: PromptAssembler 拼装 4 层 system_prompt
    Runner->>Hooks: run_before_run()
    Runner-->>Caller: emit run_start (含 system_prompt 快照)

    loop 每一步 step = 1, 2, ...
        Runner->>Runner: 检查 cancel_event & BudgetGuard(步骤/时间/Token/费用)
        Runner->>Runner: ContextManager.compact_messages() 按需折叠旧观察
        Runner->>Hooks: run_before_llm()
        Runner->>LLM: generate(messages, tools) (可响应 cancel_event)
        LLM-->>Runner: LLMResponse (content, tool_calls, usage)
        Runner->>Hooks: run_after_llm(metadata.latency_ms)
        Runner-->>Caller: emit llm_turn (含 latency_ms)

        alt 无 tool_calls
            Runner->>Runner: 写入 final_output, status = completed, 退出循环
        else 有 tool_calls
            loop 逐个执行 tool_call
                Runner->>Hooks: run_before_tool() -> HookDecision
                Runner-->>Caller: emit tool_call (含 sandbox_decision)
                alt decision == deny
                    Runner->>Runner: 构造错误 ToolResult 告知模型被沙箱拦截
                else allow / modify
                    Runner->>Tool: execute(arguments)
                    Tool-->>Runner: ToolResult
                end
                Runner->>Runner: 追踪 write_file 产物 -> task_run.artifacts (去重)
                Runner->>Runner: ContextManager.offload_tool_output() 超长落盘
                Runner->>Hooks: run_after_tool(metadata.latency_ms)
                Runner-->>Caller: emit tool_result (含 latency_ms)
                Runner->>Runner: DoomLoopDetector.record() -> warn 纠偏 / abort 熔断
            end
        end
    end

    Runner->>Hooks: run_after_run(duration_ms, artifacts)
    Runner-->>Caller: emit run_end & 返回 TaskRun
```

> **设计亮点：无循环依赖的 Duck-Typing**
> `HarnessRunner` 不直接 `import mini_agent.tools`，而是只依赖工具注册表提供 `get(name)` 和 `openai_tools_schema()`，工具实例提供 `execute()`/`run()`。这样 `harness/` 和 `tools/` 彻底解耦，单测可以随手塞入极简假工具。

---

## 三、统一领域模型与 A2A 对齐状态机

所有模块共用 `src/mini_agent/core/models.py` 这一份**唯一真源（Single Source of Truth）**，杜绝不同层来回转换数据结构：

| 模型名 | 用途 | 关键字段 |
| --- | --- | --- |
| `TaskStatus` | 对齐 A2A 规范的任务状态枚举 | `submitted`, `working`, `input_required`, `completed`, `failed`, `canceled` |
| `TaskRun` | 一次任务的完整快照（API 返回体） | `task_id`, `prompt`, `provider_name`, `status`, `final_output`, `error`, `steps`, `usage`, `artifacts`, `created_at`, `updated_at` |
| `RunEvent` | 步级可观测事件（写 `trace.jsonl` 及 SSE 推送） | `trace_id`, `step`, `event_type`, `timestamp`, `payload` |
| `Message` | 内部统一对话消息 | `role` (`system`/`user`/`assistant`/`tool`), `content`, `tool_calls`, `tool_call_id`, `name` |
| `ToolCall` / `ToolResult` | 标准化工具调用请求与执行结果 | `id`, `name`, `arguments` / `tool_call_id`, `content`, `is_error`, `metadata` |
| `LLMResponse` / `Usage` | 模型单轮响应与 Token/费用统计 | `content`, `tool_calls`, `usage` (`prompt_tokens`, `completion_tokens`, `total_tokens`, `estimated_cost_usd`), `finish_reason`, `raw_model` |

任务状态流转严格遵循 A2A 规范：

```mermaid
stateDiagram-v2
    [*] --> submitted: POST /v1/tasks 提交任务
    submitted --> working: 后台协程开始执行 HarnessRunner
    submitted --> canceled: 启动前被取消
    working --> completed: 模型返回最终答案（无 tool_calls）
    working --> failed: 预算熔断 / 死循环熔断 / 异常
    working --> canceled: 收到 cancel_event 取消信号
    completed --> [*]
    failed --> [*]
    canceled --> [*]
```

> 注：`TaskStatus.input_required` 已在枚举中预留，为后续人工审批（HITL）或二期 A2A 多轮追问做好准备。

---

## 四、配置体系与 `.env` 自动加载

配置逻辑集中在 `src/mini_agent/config.py`，由 9 个强类型 Pydantic 模型组成：
- 顶层 `AppConfig` 汇总：`ProviderConfig`、`ToolsConfig`（内含 `WebSearchConfig`）、`SandboxConfig`、`BudgetConfig`、`ContextConfig`、`AuditConfig`、`PromptConfig`。

关键机制：
1. **无外部依赖自动加载 `.env`**：`load_config()` 开头自动调用 `load_dotenv_if_present()`，依次查找当前工作目录和配置文件同目录下的 `.env` 文件，支持 `KEY=VALUE`、`export`、单双引号转义和行内注释，且**绝不覆盖 `os.environ` 中已存在的同名变量**（优先级：`os.environ` > `.env` > YAML 默认值）。
2. **环境变量占位符展开**：YAML 中支持 `${VAR}` 和 `${VAR:-default}` 语法。例如 `config.yaml` 中：
   - `minimax`（当前默认 Provider）：`model: ${MINIMAX_MODEL:-MiniMax-M3.1-Flash}`、`base_url: ${MINIMAX_BASE_URL:-https://api.minimax.cn/v1}`
   - `openai`：`base_url: ${OPENAI_BASE_URL:-https://api.openai.com/v1}`（切中转站零改配置）
3. **配置文件路径覆盖**：`build_runtime()` 支持环境变量 `MINI_AGENT_CONFIG` 覆盖默认的 `config.yaml`（Docker 容器内默认指向 `/app/config.yaml`）。

---

## 五、Provider 抽象与可配置成本定价

`src/mini_agent/providers/` 将不同厂商的 SDK 差异完全屏蔽在 `LLMProvider.generate()` 后面：

| 文件 | 职责 |
| --- | --- |
| `base.py` | 定义异步抽象类 `LLMProvider`、内置 `_MODEL_PRICING_PER_1M` 参考价表与 `estimate_cost_usd()` |
| `openai_compat.py` | 统一对接 OpenAI、MiniMax、DeepSeek、Ollama 及所有 OpenAI 兼容网关 |
| `anthropic.py` | 对接 Anthropic Claude（自动转换 system 提示词与 tool_use/tool_result 协议） |
| `factory.py` | `create_provider(name, config)` 按 `ProviderConfig.type` 实例化对应客户端 |

**成本估算优先级**（`estimate_cost_usd`）：
1. 优先使用 `config.yaml` 中为单个 Provider 配置的 `input_cost_per_1m` / `output_cost_per_1m`（显式配 `0.0` 也会生效，适合本地 Ollama 免费模型）；
2. 未配置时按模型名前缀匹配内置参考价表（如 `minimax-m3.1-flash: (0.10, 0.40)`、`minimax: (0.20, 0.80)`、`gpt-4o-mini: (0.15, 0.60)`、`deepseek-chat: (0.27, 1.10)`、`claude-3-5-sonnet: (3.00, 15.00)` 等）；
3. 均未命中时安全返回 `0.0`。

---

## 六、4 层动态 Prompt 拼装（`PromptAssembler`）

系统提示词不写死在代码里，而是由 `src/mini_agent/harness/prompt.py` 在每次任务开始前动态拼装成 4 层：

| 层级 | 来源 | 注入内容与工程作用 |
| --- | --- | --- |
| **Layer 1：静态底座 + 安全红线** | `prompts/system/base.md` + `safety.md` | 声明 ReAct 工作原则、沙箱边界与防提示词注入规则；可独立修改无需改代码 |
| **Layer 2：运行态上下文** | 实时动态采集 | ① **本地带时区时间**（`Current local time`）+ **UTC 时间**（`Current UTC time`）<br/>② 当前 Provider 与工作区目录<br/>③ **工作区顶层快照**（`Workspace entries`，忽略 `.artifacts`/隐藏/`.tmp`，排序最多 30 条，目录带 `/` 后缀；空目录显式写 `(empty)`）<br/>④ 当前已启用的工具列表 |
| **Layer 3：Skill 目录槽位** | `skill_catalog`（预留） | 为未来 Skill 渐进式披露预留标准位置，未传入时不占任何 Token |
| **Layer 4：调用方附加指令** | `system_append` | 支持单次 CLI/API 请求临时补充任务约束 |

> **为什么 Layer 2 要注入 `Workspace entries`？**
> 真实回放诊断发现：如果模型不知道工作区里到底有哪些文件，经常会多花 1 轮“盲猜读取” `README.md` 等不存在的文件。注入顶层文件清单并配合 `base.md` 的明确指令后，创建新文件时模型会直接调 `write_file`，省下整整一轮无效 Token 和耗时。

---

## 七、双入口与薄壳分层

`src/mini_agent/entry/` 提供 CLI 和 HTTP API 两种入口，核心全部委托给 `AgentRuntime`：

1. **内存态任务管理器（`entry/task_manager.py`）**：
   - 管理 `dict[str, _TaskEntry]`，维护每个任务的 `TaskRun`、`cancel_event: asyncio.Event`、`done_event: asyncio.Event`、历史事件列表和活跃 SSE 订阅队列。
   - **零竞态 SSE 订阅**：`subscribe(task_id)` 会先补发历史 `events`，再持续消费实时队列，任务结束后自动投递 `None` 哨兵关闭流。即使任务在客户端连上 `/events` 之前就已秒级跑完（离线回放常见场景），也不会丢事件或死等。
   - **即时取消**：`cancel(task_id)` 触发 `cancel_event.set()`，配合 `HarnessRunner._await_with_cancel()` 可中断正在等待中的 LLM 协程。
2. **FastAPI HTTP API（`entry/api.py`）**：
   - 通过 `create_app(...)` 工厂创建，支持直接注入 `runtime`、`llm_provider_instance` 或 `replay_path`，方便 `TestClient` 零网络单测。
   - 暴露 5 个接口：`GET /health`、`POST /v1/tasks`（支持 `wait: true/false`）、`GET /v1/tasks/{task_id}`、`GET /v1/tasks/{task_id}/events`（SSE `text/event-stream`）、`POST /v1/tasks/{task_id}/cancel`。
3. **Typer + Rich CLI（`entry/cli.py`）**：
   - 提供 `mini-agent run`（流式彩色打印每步决策、工具调用、耗时 `latency_ms`、沙箱拦截，结束后在结果面板清晰展示 `[status]`、`steps`、`tokens`、`trace_id`、估算费用、产物文件列表 `task_run.artifacts` 和回放轨迹路径 `trace.jsonl`）、`mini-agent serve` 和 `mini-agent eval`（延迟导入 `evals.runner` 避免循环依赖）。
