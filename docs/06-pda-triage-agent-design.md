# 06. PDA 业务子 Agent 与自动排障接入设计（SDK 独立部署版）

> **文档状态**：架构决策与设计沉淀稿（**尚未修改任何运行时代码**）。  
> **前置阅读**：建议配合 [docs/04-extensibility-and-roadmap.md](./04-extensibility-and-roadmap.md) 与 [docs/05-v0.2-upgrade-plan.md](./05-v0.2-upgrade-plan.md) 一起阅读；配套交互式架构图见 [跨端通用底座全景](./diagrams/ai-base-architecture.html)、[公司级 4 层架构 PPT 版](./diagrams/company-ai-base-architecture-diagram.html) 与 [PDA 排障子 Agent 链路图](./diagrams/mini-agent-architecture.html)。

本文沉淀基于 `mini-agent` 通用底座构建 **PDA 业务子 Agent（首期切入：店员无感排障与自动告警）** 的最终对齐架构——明确 **“执行去中心化（SDK / 独立容器）+ 管控与真源中心化（模型网关 + 领域 MCP）”** 的边界，给出三层工具归属铁律、CAS 鉴权防线与排障 MVP 设计。

---

## 一、总体定位：执行去中心化 + 管控与真源中心化

### 1.1 为什么 `mini-agent` 是 SDK / 基础镜像，而不是「大一统中心执行服务」
`mini-agent` 的定位是**可被各业务团队引用的运行时底座（Python SDK / 标准基础镜像）**，各业务子 Agent（如 `pda-triage-agent` 排障子 Agent、门店导购子 Agent、企划配补调子 Agent）各自**独立代码仓库、独立容器集群部署**。

刻意**不做**全公司共用的“大一统中心执行服务”，不是怕纯吞吐算力扛不住，而是为了避开 3 个来得更早的致命工程问题：
1. **故障爆炸半径不可控**：某一业务 Prompt 改炸陷入死循环或拉爆内存，全公司共用中心集群时会连累仓库 PDA 盘点、门店收银等核心产线集体 504 雪崩。
2. **多团队发版与依赖互卡**：仓储急修线上排障 Bug、门店大促期间封网、企划升依赖版本，挤在一个进程/仓库里必然互相卡脖子。
3. **快慢任务模型天生冲突**：PDA 排障要求“5 秒快速返回、弱网短连接”，商品企划可能“跑 10 分钟 + 跨天挂起等 OA 审批”，混在一个集群里超时和扩缩容策略互相打架。

### 1.2 防 SDK 碎片化反噬：该散的散，该收的收
纯野生 SDK 最大隐患是版本碎片化（安全脱敏、切模型、审计规则无法统一升级），因此必须搭配**集中式管控与共享能力层**：

| 维度 | 形态与位置 | 解决什么问题 |
| --- | --- | --- |
| **执行算力与业务编排（散）** | **`mini-agent` SDK + 各子 Agent 独立容器** | 隔离爆炸半径、独立发版、快慢任务按需扩缩容 |
| **安全、模型与预算红线（收）** | **模型合规网关（如 Envoy AI Gateway）+ 旁路审计** | 改脱敏规则、国内外数据主权路由、主备切换、封 Key **改一处全公司生效**，不受老版本 SDK 拖累 |
| **16+ 核心业务系统口径（收）** | **Layer 2 领域 MCP（Java MCP Starter 封装）** | 复用 Spring / Dubbo / Nacos，锁死**唯一业务口径**与员工数据权限，杜绝多 Agent 算账打架 |
| **运行时代码修复（收，提议中）** | **平台基础镜像 + CI 自动重建下游业务镜像** | 业务镜像只能 `FROM` 基础镜像叠加私有 Tool / prompt / 配置；底座发新版后由平台流水线批量重建并跑评测，避免版本碎片化。见 [ADR-0001](./adr/0001-deployment-shape.md) |

### 1.3 分阶段目标（以 PDA 排障切入）

| 阶段 | 核心闭环 | 人类在环（HITL）位置 |
| --- | --- | --- |
| **一期 MVP**（当前规划重点） | 店员在 PDA 对话报障 → 端侧静默捞黑匣子（按需传最新 `.xlog`）→ `pda-triage-agent` 解码切片 + 调只读域 MCP 初筛 → 去重脱敏发 Webhook 给研发 / 个人 Agent | 研发直接收到「环境 + 报错栈 + `traceId` + 初筛归因」，省去教店员传 OBS 与一线转述 |
| **二期远景**（预留契约，暂不实施） | Webhook 唤醒个人研发 Agent → 定位修复代码 → 跑单测与 `android-cli` 真机回归 → 自动提 PR | **严禁无人值守直发全门店**；个人 Agent 止步于提 PR + 附测试报告，由研发人工点击「批准发布」 |

---

## 二、核心架构决策（含已排除路线及依据）

### 2.1 端云分工：云为主、端为辅
判断能力归端还是归云，只看两条：**物理能力长在哪**、**谁离数据与风控更近**。
- **PDA 端侧（薄手脚）**：碰硬件（扫码枪/RFID）、碰当前页面状态、UI 弹窗确认、捞本地运行现场（内存黑匣子 / `.xlog` 文件）。
- **云侧 `pda-triage-agent` 容器（大脑）**：承接 `.xlog` 私钥解码、只读初筛编排、脱敏与 Webhook 发送。

> **已排除路线及依据**：
> 1. **排除「业务逻辑全放 PDA 端侧」**：PDA 存在多版本更新通道（如联百/新大陆通道停更易滞留旧版本），放端侧改字段必须全门店升 APK；门店弱网下多轮接口握手易断流；大报文落端侧也不符合响应字段最小化合规要求。
> 2. **排除「PDA 端侧自己解码 `.xlog`」**：开启加密时端侧仅有公钥无私钥，解不开；且老旧 PDA 解压扫描几十 MB 日志极易卡死或 OOM。必须「端侧只管捞、云侧用私钥解」。
> 3. **排除「PDA 端侧直发 Webhook」**：Webhook 地址与签名密钥打进 APK 一抓包就泄，外部伪造告警会轰炸研发甚至在二期诱导个人 Agent 误改代码。

### 2.2 三层工具归属铁律（Tool vs MCP 最终选型）

结合 `mini-agent` 仓库 `src/mini_agent/tools/base.py` 与公司四层架构，**不是“全做内置 Tool”也不是“全做独立 MCP”，而是严格按「归属权与复用半径」一刀切开**：

| 工具所属层级 | 选型形态 | 落到 PDA 排障的具体工具 | 核心依据 |
| --- | --- | --- | --- |
| **1. `mini-agent` 底座 SDK 层** | **SDK 内置通用 Tool / 机制** | `read_file`、`write_file`、`load_skill`、端侧桥接挂起机制、沙箱/审计 Hook | 与业务无关，所有子 Agent 开箱白嫖 |
| **2. 业务子 Agent 私有层**<br>（`pda-triage-agent` 容器内） | **子 Agent 进程内内置 `Tool`** | `decode_and_slice_xlog`、`send_incident_webhook`、端侧 3 个 `Client Tool` 代理 | **仅本子 Agent 独用**。做成子 Agent 内置 Tool 零额外网络跳数、部署极简，且因为底座是 SDK 独立仓库，**根本不会污染 `mini-agent` 内核** |
| **3. 跨子 Agent 共享业务层**<br>（16+ 核心老系统） | **Layer 2 领域 `MCP Server`**<br>（Java Starter 封装） | 排障初筛查**货架主数据、画布配置、商品/库存（COP/POS/WMS）**、未来 OA 审批 | 必须守住**唯一业务口径**与权限隔离，供 PDA 排障、门店导购、商品企划等多个子 Agent 共同复用，禁止各自在 Python Tool 里直连老接口 |

> **针对“过渡期”与“二期个人研发 Agent 复用”的务实边界**：
> - **若 Layer 2 领域 MCP 尚未就绪**：排障所需的只读业务查询可在 `pda-triage-agent` 内先隔离为独立 Adapter 模块临时直连后端；领域 MCP 上线后替换为 `MCPToolProvider` 挂载，不改主流程。
> - **二期个人研发 Agent 复用 `.xlog` 解码**：一期通过 Webhook 直接推送已解码切片和内网鉴权下载链接已覆盖 80% 场景；若二期确需按需反查更早时间窗口，走 Layer 3 **A2A** 向 `pda-triage-agent` 提问，或届时再将解码函数抽成共享 MCP，绝不提前过度拆分。

### 2.3 业务请求封装粒度：禁用裸 `http_request`
- **子 Agent 显式禁用底座自带的 `http_request`**：业务接口存在大量非标约定（如字典接口无 `code`、部分 ID 必须传 String、传 `null` 不生效），让大模型自己拼 URL/JSON 极易出错且存在内网探测越权风险。
- **按意图聚合 + 确定性规则下沉代码**：将字段裁剪、弃用货架校验、脱敏过滤全写死在工具/MCP 代码里，单场景暴露给模型的工具控制在 5~15 个以内。

---

## 三、权限、安全与网关策略（复用 CAS + 统一信封）

### 3.1 业务权限（CAS）与模型合规网关分离
- **业务身份与数据权限（100% 复用 EIP / CAS + `configure-platform`）**：沿用现有 SSO / CAS 签发包含 `brand_code`、`region`、`channel`、`store/org` 的身份信封，**禁止 AI 自行猜权限**。
- **大模型合规网关**：统一收口多模型路由、国内外数据主权合规分流、API Key 保密（**Key 绝不下发 PDA**）、主备降级与总预算限流。MVP 试点阶段先利用 `mini-agent` 自带租户配额/审计 Hook 跑通，多业务推广时接入企业级模型合规网关（如 Envoy AI Gateway）。

### 3.2 补齐 PDA 原有权限盲区（三道防线）
现有 PDA 端（`ARouterAuthCode` / `PDA_` 权限码）仅在首页菜单和按钮层隐藏入口，无路由级拦截。接入对话 Agent 后，用户一句话就可能绕过前端按钮，因此云侧 `pda-triage-agent` 必须加三道锁：
1. **身份只走 HTTP Header，绝不进大模型工具入参**：PDA 请求携带 `ssoSession`、`xTenantId`、`storeCode`，服务端验完 CAS 后由代码强制注入调用上下文；**严禁**将 `storeCode` / `userId` / `token` 暴露成工具参数让大模型填写。
2. **用本人 CAS 票据透传调领域 MCP / 后端（严禁超管代调）**：使原有门店 Data Scope 与 401/403 校验作为唯一真源继续生效。
   > **待验证（见 [ADR-0002](./adr/0002-pending-external-input.md) §3.5）**：任务挂起后恢复（尤其等 OA 审批跨天）时，本人票据可能已过期，恢复方也不持有该票据。checkpoint 只存签名后的身份声明、不存票据；恢复后调 MCP 所需的短期凭证由谁签发，需确认现有 CAS 是否支持服务端代换/委托令牌。
3. **按 `PDA_` 权限码动态裁剪工具列表**：无对应权限的工具根本不发给大模型，模型看不见也就调不到。

> **对 `v0.2` Phase 2 的配套要求**：  
> [05-v0.2-upgrade-plan.md](./05-v0.2-upgrade-plan.md) 中的 `MCPServerConfig` 除静态 `headers_env` 外，需补充 **`forward_headers`（按单次请求透传的用户态 Header 白名单，如 `X-SSO-Session`、`X-Tenant-Id`、`X-Store-Code`）**，严禁在 MCP 服务端用全局变量缓存用户凭证导致并发串号。

---

## 四、PDA 排障一期 MVP 详细设计与 `mini-agent` 对接点

### 4.1 端侧「双通道捞日志」（替代人工传 OBS）

| 通道 | 实现机制 | 耗时与负载 | 覆盖场景 |
| --- | --- | --- | --- |
| **主通道：内存黑匣子**（RingBuffer） | 在现有日志门面与 OkHttp 拦截器挂载轻量环形队列，仅留最近 3~5 分钟（约 300 条）：页面轨迹、`WARN/ERROR` 栈、失败/慢接口摘要（URL 路径、HTTP 状态码、`traceId`、业务 `code/msg`） | **毫秒级、几十 KB**<br>无需 OBS、无需解码 | **90% 线上问题**（扫码异常、提交报错、数据对不上） |
| **兜底通道：按需传最新 `.xlog`** | 仅当黑匣子信息不足（如刚发生 Crash 重启内存清空）时按需触发；端侧 `flush()` 刷盘后只上传最新 1 份分片到服务端，由云端私钥解码切片 | 秒级、几 MB<br>绝不把整本日志塞给模型 | Crash 闪退追因、长上下文追踪 |

### 4.2 一期 6 个核心能力分工

- **PDA 端侧 `Client Tools`（3 个，静默执行）**：
  1. `get_device_context`：采集门店 `storeCode`、品牌 `xTenantId`、工号、App 版本与**更新通道**（识别联百/新大陆旧包）、设备型号、栈顶 Activity、Wi-Fi/DNS 状态。
  2. `get_recent_blackbox(minutes=5)`：导出最近 N 分钟**已脱敏**的内存黑匣子轨迹。
  3. `upload_latest_xlog()`：刷盘并上传最新 1 份 `.xlog` 分片，返回临时 `file_id`。
- **`pda-triage-agent` 子 Agent 私有内置 Tools（2 个，本仓库直接实现）**：
  1. `decode_and_slice_xlog(file_id, time_window, keywords)`：用云端私钥解码 `.xlog` 并按时间窗/`traceId`/异常关键字切片。
  2. `send_incident_webhook(incident_packet)`：硬脱敏 + 异常指纹去重 + 结构化打包后，推送给企微群或二期个人 Agent。
- **跨系统只读初筛（1 个编排工具，后端数据源对接 Layer 2 领域 MCP）**：
  - `quick_triage_check(device_context, blackbox_summary)`：核对是否老版本已知问题、门店 DNS 异常，或调用**货架/画布/商品只读领域 MCP** 排查配置数据不一致（例如画布货架号与主数据不匹配），把非代码 Bug 当场拦截分流。

### 4.3 端云与中台交互架构图

```mermaid
flowchart TD
    PDA["PDA 客户端 (薄壳)<br/>CAS Header · 能力白名单 · 双通道日志"] -->|"① 发起排障对话<br/>SSE 挂起 (input_required) ⇄ POST /v1/tasks/{id}/inputs"| Agent

    subgraph SubAgent["pda-triage-agent (独立容器 · 引入 mini-agent SDK)"]
        SDK["mini-agent SDK 内核<br/>HarnessRunner · SandboxHook · AuditHook · Skill(Layer3)"]
        PrivTools["子 Agent 私有内置 Tools<br/>decode_and_slice_xlog · send_incident_webhook<br/>(显式禁用裸 http_request)"]
        SDK --- PrivTools
    end

    Agent["子 Agent HTTP/SSE 入口"] --- SDK

    SDK -->|"大模型调用"| GW["模型合规网关 (如 Envoy AI Gateway)<br/>多模型路由 · Key 保密 · 数据主权分流"]
    SDK -->|"Streamable HTTP<br/>forward_headers 透传 CAS"| MCP["Layer 2 领域 MCP 群 (Java 封装)<br/>货架主数据 / 画布 / 商品库存只读查验"]
    PrivTools -->|"硬脱敏 + 指纹去重"| WH["Webhook 告警出口<br/>企微通知 / 二期个人研发 Agent"]
```

### 4.4 与 `mini-agent` 现有代码位的精确对接
以下均为当前仓库真实存在的文件路径（见 [docs/HANDOVER.md](./HANDOVER.md)）：
- **工具定义与发现**：`src/mini_agent/tools/base.py`（`Tool`、`ToolProvider`）与 `src/mini_agent/tools/registry.py`（`ToolRegistry`），`pda-triage-agent` 通过 `extra_providers` 注入私有内置 Tool 与共享领域 MCP；
- **端侧挂起/恢复状态机**：`src/mini_agent/core/models.py` 已按 A2A 规范预留 `TaskStatus.input_required`，**但目前只是枚举值，暂停/恢复尚未实现**（`HarnessRunner` 每次从 `user_prompt` 重建状态、预算计数在内存、`TaskManager` 为内存 dict）。“SSE 发 `input_required` 暂停 → `POST /v1/tasks/{id}/inputs` 唤醒续跑”需按 [ADR-0002](./adr/0002-pending-external-input.md) 新增 `resume` 与持久化调用记录，接口草案见 [07-pending-input-protocol.md](./07-pending-input-protocol.md)；
- **排障 SOP 隔离**：利用 `src/mini_agent/harness/prompt.py` Layer 3 `skill_catalog` 槽位挂载排障 SOP `SKILL.md`；
- **端侧能力防篡改**：PDA 仅上报能力白名单标识，喂给大模型的工具 `description` 与参数 Schema 由子 Agent 服务端锁定，防抓包篡改触发 Prompt 注入；
- **真机 SSE 稳定性硬约束**：PDA OkHttp 对接 FastAPI/Uvicorn SSE 流时，须禁用长空闲连接池并避免使用缓冲整个响应体的 `BODY` 日志拦截器，防止短 keep-alive 超时断流。

---

## 五、对抗性审查：生产必守 4 条红线与 Webhook 契约

1. **红线一：全链路硬脱敏（前置拦截）**  
   针对 PDA 历史代码可能将完整响应体记入日志的暴露面，在**黑匣子写入时**与**云端 `.xlog` 解码出口**必须做双道硬过滤：仅保留 URL 路径、HTTP 状态码、`traceId`、业务 `code/msg` 与异常栈，强行剥离 `ssoSession`、Cookie、Authorization 及大段响应 `data`。
2. **红线二：异常指纹时间窗去重（防告警风暴）**  
   后端短时抖动触发全国门店集中报错时，按 `MD5(App版本 + 异常类/报错接口 + 错误码)` 做 10 分钟时间窗合并：首次立即推送，窗口内只更新 `affected_count` 与门店列表。
3. **红线三：客观证据与用户输入物理隔离（防二期 Prompt 注入）**  
   店员自由输入属于**不可信外部输入**，Webhook Payload 严禁将其与客观日志混拼：

```json
{
  "incident_id": "INC-20261202-001",
  "fingerprint": "v1.7.2:ShelvingDetailActivity:NPE:line218",
  "severity": "P1",
  "triage": {
    "likely_owner": "pda_client",
    "summary": "空指针异常，疑似基础陈列方式字段缺失未兜底",
    "affected_count": 1
  },
  "env": {
    "app_version": "1.7.2",
    "channel": "NewLand",
    "device": "Urovo DT50",
    "store_code": "URCN0126",
    "top_page": "ShelvingDetailActivity"
  },
  "evidence": {
    "trace_ids": ["abc123..."],
    "error_stack": "...",
    "recent_api_failures": [
      { "path": "/hotShelfSkcRel/batchSubmit", "http": 500, "code": "500001", "msg": "..." }
    ],
    "xlog_slice_url": "内网鉴权下载链接（可选）"
  },
  "user_report_untrusted": "店员原始反馈文本（严禁与代码证据混拼）"
}
```

4. **红线四：写操作与发布人工门禁**  
   一期排障工具严格只读；后续若扩展门店业务写操作，缺少 `requestId`/幂等键的写接口不得交给大模型直接落库，最多做到“生成参数草稿并拉起 PDA 原生确认页由店员点击提交”。

---

## 六、后续施工衔接

待启动编码时，按以下顺序与 [v0.2 升级计划](./05-v0.2-upgrade-plan.md) 衔接推进：
1. 在 `mini-agent` 底座侧完成 **Phase 0（Git 基线）**、**Phase 1（鉴权、SQLite、限流、`X-Trace-Id`）** 与 **Phase 2（`MCPToolProvider` + `forward_headers` 动态头透传）**；
2. 在 `mini-agent` SDK 侧补齐通用 **端侧 `Client Tool` 挂起/恢复机制**（基于 `TaskStatus.input_required`）；
3. 新建独立的 `pda-triage-agent` 业务工程，引入 `mini-agent` SDK，实现私有内置 Tool（`decode_and_slice_xlog`、`send_incident_webhook`），并通过配置文件对接 Layer 2 只读领域 MCP；
4. PDA 客户端侧补齐轻量内存黑匣子与能力白名单声明。
