# ADR-0002：统一「等外部输入」机制（端侧工具 / 人工确认 / OA 审批）

- 状态：**提议中**
- 日期：2026-12-03
- 关联：[07-pending-input-protocol.md](../07-pending-input-protocol.md)（接口草案）、[06 §4.4](../06-pda-triage-agent-design.md)、[05 Phase 1](../05-v0.2-upgrade-plan.md)

## 1. 背景

### 1.1 要定的事
推理过程中需要「停下来等外面给结果」时，运行时如何暂停、存状态、被唤醒、在哪个进程续跑。三类场景：
1. 端侧工具（PDA `get_device_context` / `upload_latest_xlog` 等）——秒级；
2. 端上人工确认（如打印、本人范围内的写操作）——分钟级；
3. OA 审批（跨人、动钱/库存）——小时到天级。

不在本 ADR 范围：哪些工具需要审批（见 ADR-0003）；A2A JSON-RPC 对外协议（v0.2-c）。

### 1.2 现状（标来源）
- `core/models.py:17-25`：`TaskStatus` 含 `input_required`，**仅为枚举值，全仓无暂停/恢复实现**（代码核实，grep 无 resume）。
- `harness/runner.py:186-198`：每次 `run` 从 `user_prompt` 重建 messages，新建 `BudgetGuard` / `DoomLoopDetector` / `ContextManager`；无从中途状态继续的入口（代码核实）。
- `harness/guardrails.py`：墙钟预算用进程内单调时钟，死循环计数在内存（代码核实，经子代理审查）。
- `runner.py:566`：超长工具输出卸载到本机 `workspace/.artifacts`；同一轮多个 tool_call 串行执行（`runner.py:453`）（代码核实）。
- `entry/task_manager.py:49`：任务存在进程内 `dict`（代码核实）。`docs/05` Phase 1 计划加 `SQLiteTaskStore`，内存 dict 仍负责 SSE 队列。
- **文档与代码冲突（已于本 ADR 提出时同步修正 06）**：`docs/06` §4.4 原写 `input_required`「直接承载 SSE 暂停 → POST tool_result 唤醒续跑」，实际需要新增实现，不是「直接承载」。

### 1.3 约束
| 约束 | 当前值 |
| --- | --- |
| 单个子 Agent 是否多副本部署 | **缺**（决定存储后端，见 §3） |
| 端侧工具超时容忍 | **缺**（PDA 弱网，建议实测） |
| OA 审批最长等待 | **缺** |

## 2. 备选方案

| | A. 进程内挂起（await Future） | B. 三套机制各做各的 | C. 一个持久化的「待输入调用」原语（推荐） |
| --- | --- | --- | --- |
| 做法 | runner 在协程里等结果，SSE 连接保持 | 端侧工具用 A；端上确认单独接口；OA 用 DBOS 工作流 | 每个外部调用落一条持久记录；任务转 `input_required` 后释放进程；结果到达后任意进程 `resume` |
| 代价 | 最省代码 | 三份状态机、三套超时与幂等 | 要改 runner：可恢复的循环状态 |
| 会怎么死 | 重启/扩容即丢任务；OA 等三天占着协程 | 三处行为不一致，审计对不齐 | checkpoint 漏存某项状态，恢复后预算/去重行为错乱 |

## 3. 决定（提议）
采用 **C**。三类场景只在「谁给结果、截止时间多长」上不同，机制只有一个。

运行时需新增（落地清单，均为待实现）：
1. **工具调用记录**：每个外部调用一条记录 `{task_id, call_id, tool, args, kind(client|confirm|approval), deadline, status(pending|resolved|expired), result}`。同一轮多个 tool_call 各自一条，恢复时跳过已 resolved 的，**不重放**。
2. **可恢复的循环状态**：checkpoint 存 messages、已用 steps / tokens / cost、**已用的执行时长（不含等待时长）**、死循环检测窗口。墙钟预算改为只计执行时间。
3. **`HarnessRunner.resume(task_id)`**：从 checkpoint 继续；`before_run` / `after_run` 钩子在恢复时不重复触发（新增 `on_resume`）。
4. **卸载文件进共享存储**：多副本时 `.artifacts` 改放对象存储；单副本可保持本地盘。
5. **身份不随 checkpoint 存票据**：只存签名过的身份声明（含 `audience`：customer / employee，供 ADR-0004 内容安全分档）；恢复后调 MCP 用重新签发的短期凭证（来源待定，见待验证）。MCP 连接在恢复时重建。

存储后端：沿用 `docs/05` 的 `TaskStore` 接口——
- 单副本：SQLite 即可（与 `docs/05` 一致，不新增组件）；
- 多副本：切 Postgres，接口不变。
**不引入 Redis、不引入 DBOS**。DBOS 的引入条件：出现 ≥ 3 个跨天、多步人工节点的流程，且手写状态机已出现重复代码。

## 4. 后果
- 好处：端侧工具、人工确认、OA 审批共用一套超时、幂等、审计与观测。
- 代价：runner 改造量最大的一项；`BudgetConfig.max_wall_seconds` 语义变化（只计执行时间），需在配置文档注明。
- 需同步修改：`docs/06` §4.4 表述；`docs/04` 路线图 v0.2-c 的 HITL 项指向本 ADR。

## 5. 未决 / 待验证
- **未决**：存储后端 SQLite 还是 Postgres——取决于单个子 Agent 是否多副本。
- **待验证**：CAS 票据过期后，恢复时由谁签发调用 MCP 的短期凭证（现有 CAS 是否支持服务端代换 / 委托令牌）。
- **待验证**：PDA 弱网下端侧工具的合理超时，需真机实测（参考全局守则：静置 >5 秒后多轮请求场景）。
