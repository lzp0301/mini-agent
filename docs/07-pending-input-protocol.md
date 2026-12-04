# 07. 「等外部输入」接口与数据契约草案

> 状态：**草案**，依据 [ADR-0002](./adr/0002-pending-external-input.md)、[ADR-0003](./adr/0003-tool-risk-level.md)。以下接口均**尚未实现**。

## 一、端到端时序

```mermaid
sequenceDiagram
    participant C as 端侧 / 审批方
    participant API as 子 Agent HTTP 入口
    participant R as HarnessRunner
    participant S as TaskStore

    C->>API: POST /v1/tasks {prompt, client_tools[]}
    API->>R: run(task)
    R->>R: 模型请求调用 client tool
    R->>S: 写 pending_call + checkpoint，状态 input_required
    R-->>C: SSE event: input_required {call_id, tool, args, deadline}
    Note over R: 释放进程，不在内存里等
    C->>API: POST /v1/tasks/{id}/inputs {call_id, result}
    API->>S: 按 call_id 幂等写入结果
    API->>R: resume(task_id)（任意副本）
    R->>S: 读 checkpoint，跳过已完成调用
    R-->>C: SSE 继续推送事件（支持 Last-Event-ID 补发）
```

## 二、创建任务：声明端侧能力

`POST /v1/tasks`（扩展现有接口，`entry/api.py:164`）

```json
{
  "prompt": "扫码提交一直报错",
  "client_tools": ["get_device_context", "get_recent_blackbox", "upload_latest_xlog"]
}
```

- `client_tools` 只是**能力标识白名单**；工具描述与参数 Schema 由服务端锁定（沿用 `docs/06` §4.4 防篡改要求）。
- 身份只走 Header（`docs/06` §3.2），不进请求体。

## 三、SSE 事件：`input_required`

```json
{
  "seq": 42,
  "type": "input_required",
  "task_id": "t_123",
  "call_id": "c_7f3a",
  "kind": "client",
  "tool": "get_device_context",
  "args": {},
  "deadline": "2026-12-03T10:00:30Z"
}
```

| 字段 | 说明 |
| --- | --- |
| `seq` | 单任务内单调递增，作为 SSE `id`；断线重连带 `Last-Event-ID` 从 TaskStore 补发 |
| `kind` | `client`（端侧工具）/ `confirm`（端上确认）/ `approval`（OA 审批） |
| `deadline` | 超时后按工具配置：把 `{"error":"timeout"}` 作为工具结果交给模型，或任务失败 |

## 四、回传结果

`POST /v1/tasks/{task_id}/inputs`

```json
{
  "call_id": "c_7f3a",
  "result": {"store_code": "S001", "app_version": "3.2.1"},
  "error": null
}
```

| 情况 | 响应 |
| --- | --- |
| 首次提交、call 处于 pending | `202 Accepted`，触发 resume |
| 重复提交同一 `call_id` | `200`，返回首次结果，不重复 resume（幂等） |
| call 已超时 | `409 Conflict`，`{"reason":"expired"}` |
| `call_id` 不属于该任务 / 身份不匹配 | `404` / `403` |

- `kind=approval` 时，`result` 必须带审批凭证（格式待定，见 ADR-0003 待验证），领域 MCP 侧二次校验。
- 大文件不走本接口：端侧先上传得到 `file_id`，`result` 里只放 `file_id`。上传接口当前不存在（`entry/api.py` 只有 103–203 行的任务与只读文件接口），需随 PDA MVP 新增。

## 五、存储契约（TaskStore 扩展，后端 SQLite/Postgres 通用）

```sql
CREATE TABLE pending_calls (
  task_id    TEXT NOT NULL,
  call_id    TEXT NOT NULL,
  kind       TEXT NOT NULL,          -- client | confirm | approval
  tool       TEXT NOT NULL,
  args_json  TEXT NOT NULL,
  deadline   TIMESTAMP NOT NULL,
  status     TEXT NOT NULL,          -- pending | resolved | expired
  result_json TEXT,
  resolved_at TIMESTAMP,
  PRIMARY KEY (task_id, call_id)
);

CREATE TABLE task_checkpoints (
  task_id        TEXT PRIMARY KEY,
  messages_json  TEXT NOT NULL,
  steps_used     INTEGER NOT NULL,
  tokens_used    INTEGER NOT NULL,
  cost_used_usd  REAL NOT NULL,
  exec_seconds   REAL NOT NULL,      -- 只计执行时间，不含等待
  doom_window_json TEXT NOT NULL,
  identity_claims_json TEXT NOT NULL, -- 签名后的身份声明，不存票据
  updated_at     TIMESTAMP NOT NULL
);

CREATE TABLE task_events (
  task_id  TEXT NOT NULL,
  seq      INTEGER NOT NULL,
  payload_json TEXT NOT NULL,
  PRIMARY KEY (task_id, seq)
);
```

## 六、超时扫描
需要一个周期任务把过期的 `pending` 标为 `expired` 并 resume 任务。单副本用进程内定时器即可；多副本时用数据库行锁（`SELECT ... FOR UPDATE SKIP LOCKED`，仅 Postgres）避免重复处理。**不为此引入调度中间件。**

## 七、待验证
- 端侧超时阈值需 PDA 真机弱网实测。
- 每步写 checkpoint 的写入量在目标并发下是否可接受：用压测脚本测量 P99 写延迟后再定，当前无数据。
