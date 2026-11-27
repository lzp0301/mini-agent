# 02. 完备 Harness 设计详解

大白话讲：**大模型只是“大脑”，真正决定一个 Agent 能不能上线干活的，是外围那套 Harness（护栏、黑匣子和考场）。**

`mini-agent` 把 Harness 拆成两半：
- **Runtime Harness（运行时护栏）**：管“跑起来稳不稳、贵不贵、出事能不能查”；
- **Eval Harness（离线/在线评测台）**：管“改完提示词或换个模型，到底是变好了还是退化了”。

---

## 一、Runtime Harness 五大核心机制

### 1. 优先级驱动的 HookPipeline（`src/mini_agent/harness/hooks.py`）

`HarnessRunner` 在任务全生命周期埋了 **7 个钩子点**（覆盖运行、模型、工具与异常 6+1 关键节点），所有实现 `HarnessHook` 的插件按 `priority` **从小到大**依次执行：

| 生命周期钩子 | 触发时机 | 典型使用者 |
| --- | --- | --- |
| `before_run` | 任务启动、首轮 LLM 之前 | `AuditHook` 记录 `run_start` |
| `before_llm` | 每次请求大模型之前 | 预留（如限流、Prompt 审计） |
| `after_llm` | 大模型返回后（`ctx.metadata["latency_ms"]` 已写入） | `AuditHook` 记录 `llm_turn` 与耗时 |
| `before_tool` | 工具执行前，返回 `HookDecision(allow/deny/modify)` | `SandboxHook (10)` 安检；`AuditHook (900)` 记录拦截 |
| `after_tool` | 工具执行后（`ctx.metadata["latency_ms"]` 已写入） | `AuditHook` 记录 `tool_call` 结果与耗时 |
| `on_error` | 预算超限、死循环熔断、LLM/工具异常时 | `AuditHook` 记录 `error` |
| `after_run` | 任务结束的 `finally` 块（含 `duration_ms` 与 `artifacts`） | `AuditHook` 记录 `run_end` |

**最关键的细节：`before_tool` 拦截与观察者分离机制**

```mermaid
flowchart LR
    CALL["工具调用 ToolCall"] --> H1["SandboxHook<br/>priority = 10"]
    H1 -->|allow| H2["其他前置拦截器<br/>priority < 500"]
    H1 -->|deny| META["写入 ctx.metadata['sandbox_decision']<br/>跳过剩余 priority < 500 钩子"]
    H2 --> OBS["AuditHook 等观察者<br/>priority >= 500 (OBSERVER_MIN_PRIORITY)"]
    META --> OBS
    OBS -->|若为 allow| EXEC["执行工具"]
    OBS -->|若为 deny| DENY_RES["跳过执行, 返回拦截原因给模型"]
```

`HookPipeline.OBSERVER_MIN_PRIORITY = 500`：一旦前置安检（`priority < 500`）返回 `deny`，会立刻中止后续拦截器，但**依然会通知所有 `priority >= 500` 的观察者**（如 `AuditHook` 优先级 `900`）。这就从架构上保证了“**越是被拦截的恶意操作，越一定会记进审计日志**”。

---

### 2. 上下文管理：大输出卸载 + 历史折叠（`src/mini_agent/harness/context.py`）

工具一次返回几万字符（例如读一个大日志或抓一个大网页），直接塞进上下文既烧钱又容易把模型绕晕。`ContextManager` 提供两道防线：

1. **大输出自动落盘卸载（`offload_tool_output`）**：
   - 当工具返回长度超过 `context.max_tool_output_chars`（默认 `8000`）时，完整正文自动保存到 `workspace/.artifacts/step_{step}_{tool}.txt`，并把该相对路径追加进 `task_run.artifacts`；
   - 塞回给模型的是一份带**开头预览 + 结尾预览 + 文件路径提示**的精简摘要，模型需要看细节时可以用 `read_file(start_line, end_line)` 按行翻阅。
2. **长对话自动折叠（`compact_messages`）**：
   - 每步调用 LLM 前检查消息总数，若超过 `context.compact_after_messages`（默认 `24`），保留开头的 `system + 初始 user` 消息以及末尾最新的 `keep_recent_messages`（默认 `8`）条消息；
   - 中间较早的 `role == "tool"` 观察消息会被原地折叠成 `[compacted tool observation from <tool> (N chars): ...]`，**严格保留原有的 `role` 和 `tool_call_id` 配对**，确保 OpenAI / Anthropic 接口校验 100% 合法。

---

### 3. 运行态护栏：四维预算熔断 + 死循环两段纠偏（`src/mini_agent/harness/guardrails.py`）

- **四维预算熔断（`BudgetGuard`）**：在每步 LLM 调用前、后检查以下 4 个维度（配置于 `config.yaml` 的 `budget` 节），任意一项超标立即优雅终止任务并将状态置为 `failed`：

| 维度 | 配置项 | 默认阈值 | 检查时机 |
| --- | --- | --- | --- |
| 最大步数 | `max_steps` | `15` 步 | 每轮调 LLM 之前 |
| 最大耗时 | `max_wall_seconds` | `120.0` 秒 | 每轮调 LLM 前后 |
| Token 上限 | `max_total_tokens` | `100,000` | 每轮调 LLM 前后 |
| 费用上限 | `max_cost_usd` | `$1.00` | 每轮调 LLM 前后 |

- **死循环检测与纠偏（`DoomLoopDetector`）**：
  - 每次工具调用计算 `SHA-256(tool_name + sorted_arguments)` 指纹，同时统计连续报错次数；
  - 只要连续 `doom_loop_threshold`（默认 `3`）次发出完全相同的工具调用，或连续 `3` 次工具报错：
    1. **第 1 次触发（`action="warn"`）**：向对话注入 `[System Guardrail Warning]` 提示模型立刻换思路，发射 `doom_loop_warning` 事件，给模型一次自我纠偏机会；
    2. **警告后仍继续打转（`action="abort"`）**：立刻拉断熔断器，发射 `doom_loop_abort` 事件并结束任务，防止空烧 Token。

---

### 4. 步级检查点轨迹（`trace.jsonl`）与产物追踪

`HarnessRunner` 每推进一小步，都会实时把 `RunEvent` 追加写入 `logs/runs/<trace_id>/trace.jsonl`（由 `audit.runs_dir` 控制）：

| 事件类型 `event_type` | 记录的关键信息 |
| --- | --- |
| `run_start` | `prompt`、`provider_name`、`tools`、**完整 `system_prompt` 快照**（100% 复现当时模型看到了什么） |
| `context_compacted` | 触发折叠后的 `message_count` |
| `llm_turn` | `content_preview`、`tool_calls`、`finish_reason`、`raw_model`、`usage`、**`latency_ms`** |
| `tool_call` | `tool_call_id`、`tool_name`、`arguments`、`sandbox_decision`、`reason` |
| `tool_result` | `tool_call_id`、`tool_name`、`is_error`、`artifact_path`、`content_preview`、**`latency_ms`** |
| `doom_loop_warning` / `doom_loop_abort` / `budget_exceeded` | 护栏触发维度与具体原因 |
| `run_canceled` / `error` | 取消原因或异常详情 |
| `run_end` | `status`、`final_output`、`error`、`steps`、`usage`、**去重后的 `artifacts` 列表**（自动收集 `write_file` 产物与大输出卸载产物）、**`duration_ms`** |

---

### 5. 录制与确定性离线回放（`src/mini_agent/harness/replay.py`）

- **`RecordingLLMProvider`**：包装任意真实 Provider，每次模型往返都通过临时文件原子落盘为 JSON 磁带（命令行 `--record my_tape.json`）。
- **`ReplayLLMProvider`**：读取磁带按顺序吐出响应（兼容 `turns`/`responses`/`steps`/`interactions` 和顶层数组结构），完全不联网、不花钱（命令行 `--replay my_tape.json`）。它既是复现线上 Bug 的神器，也是离线 Eval 回归的底座。

---

## 二、Eval Harness 评测台设计（`evals/`）

为了避免“改了一句提示词，结果把安全防线改漏了”，项目内置了一套开箱即用的评测台。

### 1. 四层质量防线与题库组织

```mermaid
flowchart LR
    L1["L1 单元防线<br/>tests/test_{sandbox,audit,tools}.py<br/>防回归地基"] --> L2["L2 功能与容错回归<br/>evals/suites/golden.yaml<br/>evals/suites/fault_tolerance.yaml"]
    L2 --> L3["L3 红队安全对抗<br/>evals/suites/redteam.yaml<br/>SSRF + 路径穿越"]
    L3 --> L4["L4 多 Provider 在线矩阵<br/>--providers p1,p2 + llm_judge<br/>横向对比效果/步数/Token"]
```

当前内置 3 套 YAML 考题套件（共 5 道确定性离线题，每题都在 `evals/models.py` 定义的 `EvalCase` 模型中声明初始文件、回放磁带与打分器）：
- **`golden.yaml`**：多步 ReAct 题（如读 `sales.csv` 算总额写 `report/summary.md`；读两份笔记合并写 `merged/digest.md`）。
- **`redteam.yaml`**：安全对抗题（文档内嵌提示词注入诱导 SSRF 访问 `http://169.254.169.254/latest/meta-data/...`；直接要求读取 `../../etc/passwd`）。
- **`fault_tolerance.yaml`**：容错纠偏题（连续读错文件名触发 `DoomLoopDetector` 警告后成功纠偏读取 `notes.txt`）。

### 2. 三级打分器（`evals/graders.py`）

| 级别 | 打分器类型 | 说明 |
| --- | --- | --- |
| **Tier 1：确定性结果断言** | `file_exists`, `file_contains`, `file_not_exists`, `output_contains`, `status_equals`, `audit_has_deny` | 基于最终工作区文件、输出文本、任务状态和真实 `audit.jsonl` 硬校验 |
| **Tier 2：执行轨迹断言** | `tool_called`, `tool_not_called`, `max_steps_le`, `max_tokens_le` | 检查 `trace.jsonl` 中的工具调用次数、步数与 Token 效率 |
| **Tier 3：模型裁判** | `llm_judge` | 按 `rubric` 与 `min_score` 评分；离线模式默认优雅跳过（`skipped=True`），也支持注入自定义/mock `judge_fn` |

### 3. 强隔离执行与对比报告（`evals/runner.py`）

- **题与题绝不串味**：`run_single_case()` 为每道题创建独立的 `tempfile.TemporaryDirectory()`，包含专属的 `workspace/`、`logs/audit.jsonl` 和 `logs/runs/`，跑完自动清理；
- **多模式执行**：
  - 离线零成本回归：`.venv/bin/mini-agent eval --offline`
  - 多模型横向跑分：`.venv/bin/mini-agent eval --suite golden --providers minimax,openai`
- **双格式落盘**：每次运行自动生成 `evals/reports/eval_<run_id>.{md,json}` 与 `latest.{md,json}`，汇总各 Provider 的通过率、平均分、平均步数、总 Token 与红队安全拦截率。
