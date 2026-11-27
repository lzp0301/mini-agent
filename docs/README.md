# mini-agent 知识库文档（v0.1）

> **快速接手入口**：如果你是首次接手本仓库的开发者或新 AI 会话，请优先阅读 [**项目交接文档（docs/HANDOVER.md）**](./HANDOVER.md)，5 分钟掌握当前状态、启动命令、架构红线、实测基线与下一步施工顺序。

欢迎阅读 **mini-agent** 架构与工程设计文档。本知识库完全基于当前仓库真实代码沉淀，帮助你快速看懂系统是怎么搭起来的、为什么这样设计、安全边界在哪里，以及后续怎么平滑扩展。

---

## 一、项目定位

一句话说清 `mini-agent` 是什么：

> **一个“单 Agent + 完备 Harness”的极简标杆底座——用清晰可读的原生 Python 代码，把生产级 Agent 最容易踩坑的运行时护栏、双层安全沙箱、独立审计和离线评测台一次性做扎实。**

它刻意**不做**的事（遵循奥姆剃刀原则）：
- 不引入重型黑盒编排框架，核心 ReAct 循环直接基于原生 Tool Calling 实现；
- 首期不强行堆砌多 Agent 编排、向量库或复杂前端，而是把 **MCP / Skill / A2A** 的接口口子留干净，需要时零侵入接入。

---

## 二、阅读导航

| 文档 | 核心主题 | 适合谁看 |
| --- | --- | --- |
| [HANDOVER.md](./HANDOVER.md) | 项目交接总览：当前状态、快速启动、6 条架构红线、实测 vs 未执行清单与排错回放指南 | 新接手开发者 / 新 AI 会话首选 |
| [01-architecture.md](./01-architecture.md) | 整体分层架构、ReAct 循环、A2A 领域模型、配置与 `.env` 加载、Provider 定价、4 层 Prompt 与双入口 | 所有刚接触本仓库的同学 |
| [02-harness-design.md](./02-harness-design.md) | Runtime Harness（Hook 管线、上下文卸载/折叠、四维预算与死循环护栏、步级轨迹与录制回放）与 Eval Harness 评测台 | 关注 Agent 稳定性、可观测性与评测体系 |
| [03-security-sandbox-audit.md](./03-security-sandbox-audit.md) | 文件/网络应用沙箱、Docker 只读加固容器、独立脱敏审计账本与耗时记录 | 关注安全攻防、防 SSRF/路径穿越与合规审计 |
| [04-extensibility-and-roadmap.md](./04-extensibility-and-roadmap.md) | MCP / Skill / A2A 三大预留扩展位详解、v0.1 能力边界与 v0.2 演进路线 | 计划二次开发或推进生产落地 |
| [05-v0.2-upgrade-plan.md](./05-v0.2-upgrade-plan.md) | v0.2 演进落地施工 Plan（Git 基线、安全接入四件套、真 MCP、Skill 渐进加载、真实 Eval 与 A2A 挂载） | 准备分阶段推进 v0.2 工程落地 |

---

## 三、项目目录地图

```text
mini-agent/
├── config.yaml                         # 统一配置文件（Provider、工具、沙箱、预算、上下文、审计、Prompt）
├── .env.example                        # 环境变量模板（真实密钥放本地 .env，已被 .gitignore 忽略）
├── Dockerfile                          # 多阶段构建 + 非 root appuser (UID 1000) + 只读兼容软链
├── docker-compose.yml                  # 安全加固部署（read_only、cap_drop ALL、可选 searxng profile）
├── prompts/system/
│   ├── base.md                         # Layer 1：通用执行原则（禁止盲猜不存在文件）
│   └── safety.md                       # Layer 1：安全红线与防提示词注入约束
├── src/mini_agent/
│   ├── config.py                       # 9 个 Pydantic 配置模型 + 无依赖 .env 加载 + ${VAR:-default} 展开
│   ├── app.py                          # AgentRuntime 与 build_runtime() 统一装配入口
│   ├── core/models.py                  # TaskStatus/TaskRun/RunEvent/Message/ToolCall/Usage 等唯一领域模型
│   ├── providers/                      # LLMProvider 抽象、OpenAI 兼容、Anthropic、工厂与成本估算
│   ├── harness/                        # Runtime Harness：hooks / prompt / context / guardrails / replay / runner
│   ├── sandbox/                        # FilesystemSandbox / NetworkSandbox / SandboxHook / 异常体系
│   ├── audit/                          # 递归脱敏 redactor / 独立 JSONL logger / AuditHook
│   ├── tools/                          # Tool/ToolProvider(MCP) / ToolRegistry / 4 个内置工具
│   └── entry/                          # TaskManager / FastAPI(SSE) / Typer+Rich CLI / A2A AgentCard 扩展位
├── evals/                              # Eval Harness：models / graders / runner / 3 套 YAML 题库 / 离线磁带
├── tests/                              # 6 组单元与集成测试（沙箱、审计、工具、Harness、API/CLI、离线评测）
└── docs/                               # 本知识库文档
```

---

## 四、当前 v0.1 工程基线

基于当前代码的实测验收状态：

| 检查项 | 命令 | 实测基线 |
| --- | --- | --- |
| 全量单元与集成测试 | `.venv/bin/pytest -v` | **61 passed**（覆盖沙箱、审计、工具、Harness、流式输出、API/Web/SSE/Cancel、CLI、离线评测） |
| 离线确定性评测台 | `.venv/bin/mini-agent eval --offline` | **5/5 (100.0%)**，平均分 **1.00** |
| 红队安全对抗拦截率 | `evals/suites/redteam.yaml` | **100.0%**（路径穿越 + 云元数据 SSRF 全部拦截并落审计日志） |
| 容器部署加固校验 | `docker-compose.yml` & `Dockerfile` | 非 root、`read_only: true`、`cap_drop: [ALL]`、`no-new-privileges:true` 全部就绪 |
