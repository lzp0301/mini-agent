# mini-agent

一个**轻量、安全、可观测、可评测**的极简通用 AI Agent 运行时。

不堆花哨框架，用清晰可读的 Python 代码把一个生产级 Agent 最关键的骨架做扎实：
- **Runtime Harness 引擎**：ReAct 多步循环、Hook 扩展管线、大输出自动卸载、上下文压缩、预算熔断、死循环检测与纠偏、录制与离线回放。
- **双层安全隔离**：代码内文件沙箱（防路径穿越/软链逃逸）+ 网络沙箱（防 SSRF/私网 IP/302 跳转内网）+ 容器只读加固（非 root、去权限、限流）。
- **独立审计与轨迹**：每一次模型调用、工具执行、沙箱拦截都先脱敏再写入独立 JSONL，绝不放进 Agent 可读写的 `workspace/`。
- **内置 Eval Harness 评测台**：离线磁带 0 成本回归 + 多 Provider 横向打分矩阵 + 红队安全对抗题。

---

## 一、架构概览

```text
CLI (Typer+Rich) / HTTP API (FastAPI + SSE) / A2A 扩展位
                       │
                app.py 运行时组装
                       │
      ┌────────────────┴────────────────┐
      ▼                                 ▼
Runtime Harness                    安全与审计层
- PromptAssembler (分层提示词)     - FilesystemSandbox (工作区隔离)
- HarnessRunner (ReAct + 检查点)   - NetworkSandbox (防 SSRF/重定向校验)
- ContextManager (大输出卸载/压缩) - SandboxHook (priority=10 前置安检)
- Guardrails (四维预算+死循环熔断) - AuditHook (priority=900 脱敏落盘)
- Recording / Replay (录制回放)
      │
      ├── Providers: OpenAI 兼容接口 / Anthropic Claude
      └── Tools: read_file, write_file, http_request, web_search(可选)
```

目录分工：
- `config.yaml`：统一配置文件（模型 Provider、沙箱白黑名单、预算、工具开关）。
- `prompts/system/`：可独立编辑的系统提示词（`base.md`、`safety.md`）。
- `workspace/`：Agent 唯一可读写的工作目录（严禁放密钥和日志）。
- `logs/audit.jsonl`：脱敏后的审计流水（独立于 `workspace/`）。
- `logs/runs/<trace_id>/trace.jsonl`：单次任务的完整步骤检查点轨迹。
- `evals/`：评测题库（`golden`、`redteam`、`fault_tolerance`）与离线回放磁带。

---

## 二、快速启动

### 方式 A：本地使用 `uv` 运行（推荐开发调试）

```bash
# 1. 创建虚拟环境并安装全部依赖（含测试工具）
uv sync --all-extras
# 或：uv venv && uv pip install -e ".[dev]"

# 2. 复制环境变量模板并填入你的 API Key
cp .env.example .env
# 编辑 .env，例如填入 OPENAI_API_KEY 或 ANTHROPIC_API_KEY
# 同时生成一个 API 鉴权 Key（HTTP 服务 fail-closed，未配置会拒绝启动）：
#   openssl rand -hex 32   -> 写入 .env 的 MINI_AGENT_API_KEY

# 3. 命令行直接跑一个任务
.venv/bin/mini-agent run "在工作区创建一个 hello.txt，写入当前问候语并读出来确认"

# 4. 或启动 HTTP 服务（内置浏览器直连对话页 + SSE 实时流）
.venv/bin/mini-agent serve --port 8000
# 默认只监听 127.0.0.1；启动后直接在浏览器打开 http://127.0.0.1:8000
# 即可与 Agent 实时对话、查看每步工具调用与产物预览（页面会提示粘贴 API Key）
```

> **对外暴露的硬闸门**：`--host` 默认 `127.0.0.1`。若显式指定非回环地址（如 `0.0.0.0`），
> 而 `security.require_auth=false` 或 `security.api_keys` 为空，`serve` 会拒绝启动。

> **启动报错 `Refusing to start: ... no API key is configured`？**
> 这是**预期行为**（fail-closed），不是 bug。服务在没有 API Key 时拒绝启动，避免裸奔。
> 三条出路任选其一：
>
> ```bash
> # 1. 生成一个 key 写进 .env（推荐）
> echo "MINI_AGENT_API_KEY=$(openssl rand -hex 32)" >> .env
>
> # 2. 或者写进 config.yaml 的 security.api_keys
> #    security:
> #      api_keys: ["<你的 key>"]
>
> # 3. 或者仅本机调试时显式关掉鉴权
> #    security:
> #      require_auth: false
> ```
>
> 改完直接重启 `serve`。浏览器打开 `http://127.0.0.1:8000` 时，页面会提示粘贴这个 key。

> **首次启动卡住或 `TimeoutError`（MCP server 初始化超时）？**
> `uvx` 第一次拉取 MCP server 依赖包可能要几十秒，超过默认的 30 秒超时。
> 预热一下再启动即可：
> ```bash
> uvx --python 3.13 mcp-server-tapd --help   # 首次下载，之后走缓存
> ```
> 或者临时把 `config.yaml` 里该 server 的 `enabled` 设为 `false`。

> 也可以先不填任何 API Key，直接用离线磁带体验：
> ```bash
> .venv/bin/mini-agent run "演示离线回放" --replay evals/fixtures/offline_react_tape.json
> ```

### 方式 B：Docker Compose 安全部署（推荐生产/沙箱运行）

```bash
# 1. 准备环境变量与挂载目录
cp .env.example .env
mkdir -p workspace logs

# 2. 构建并启动（默认非 root、只读根文件系统、丢弃全部 Linux Capabilities）
docker compose up -d --build

# 3. 检查健康状态
curl http://localhost:8000/health
```

---

## 三、配置大模型 Provider

打开 `config.yaml`，在 `providers` 下可配置多个模型源，并通过 `default_provider` 指定默认项：

```yaml
default_provider: openai

providers:
  openai:
    type: openai_compatible
    model: gpt-4o-mini
    base_url: null                  # DeepSeek / vLLM / Ollama 可填自定义兼容地址
    api_key_env: OPENAI_API_KEY
    timeout_seconds: 60.0
    temperature: 0.2
    max_tokens: 4096

  deepseek:
    type: openai_compatible
    model: deepseek-chat
    base_url: https://api.deepseek.com/v1
    api_key_env: DEEPSEEK_API_KEY
    timeout_seconds: 60.0
    temperature: 0.2
    max_tokens: 4096

  anthropic:
    type: anthropic
    model: claude-3-5-sonnet-latest
    api_key_env: ANTHROPIC_API_KEY
```

运行单个任务时可随时切换模型，无需改配置文件：

```bash
.venv/bin/mini-agent run "帮我总结 workspace/report.md" --provider anthropic
```

---

## 四、开启可选 `web_search`

默认配置下 `tools.web_search.enabled: false`，`web_search` 工具**不会注册**，零外部依赖。按需启用：

1. **云端搜索（Tavily / Brave）**：
   - 在 `config.yaml` 中将 `tools.web_search.enabled` 设为 `true`，`provider` 设为 `tavily` 或 `brave`。
   - 在 `.env` 中设置对应的 `TAVILY_API_KEY` 或 `BRAVE_API_KEY`。
2. **本地自托管（SearXNG）**：
   - 在 `config.yaml` 中将 `tools.web_search.enabled` 设为 `true`，`provider` 设为 `searxng`，`searxng_url` 指向 `http://searxng:8080`。
   - 启动时附带 `searxng` profile：
     ```bash
     docker compose --profile searxng up -d
     ```

---

## 五、浏览器对话页、HTTP API 与 SSE 流式调用

启动 `mini-agent serve` 后，直接用浏览器访问 **`http://127.0.0.1:8000`** 即可打开内置零构建单页对话工作台：
- 支持下拉切换已配置的模型 Provider、附加 `system_append` 指令、实时流式查看 ReAct 思考/工具调用/沙箱判定/耗时，以及点击生成的产物文件直接只读预览；
- 任务运行中可随时点击「停止/取消」中断执行。

**API 鉴权**：除 `GET /`（静态页面外壳）与 `GET /health`（容器探针）外，所有接口
（含 `/docs`、`/openapi.json`、`/redoc`）都必须携带 API Key：

```bash
# 方式一：Authorization: Bearer
curl http://localhost:8000/v1/meta -H "Authorization: Bearer $MINI_AGENT_API_KEY"
# 方式二：X-API-Key
curl http://localhost:8000/v1/meta -H "X-API-Key: $MINI_AGENT_API_KEY"
```

未携带或携带错误 key 一律返回 `401 {"detail": "Unauthorized"}`（不回显收到的 key）。
唯一例外是 SSE 端点支持 `?token=<key>` 查询参数（浏览器 `EventSource` 无法设置请求头）。

同时提供以下 HTTP 接口（任务状态遵循 A2A 规范：`submitted -> working -> completed / failed / canceled`）：

- `GET /`：内置浏览器直连对话页面（公开）。
- `GET /health`：查看服务状态、默认 Provider、已启用工具列表（公开）。
- `GET /v1/meta`：获取默认 Provider、可用模型摘要（不含任何密钥）与已启用工具列表。
- `GET /v1/workspace/files/{file_path}`：经 `FilesystemSandbox` 校验后的只读产物文件预览（越界返回 403）。
- `POST /v1/tasks`：提交任务（支持 `wait: true` 同步等待或默认异步返回 `task_id`）。
- `GET /v1/tasks/{task_id}`：查询任务状态与最终结果。
- `GET /v1/tasks/{task_id}/events`：SSE（`text/event-stream`）实时推送每一步执行事件，任务结束自动断开。
- `POST /v1/tasks/{task_id}/cancel`：触发取消运行中的任务。

快速示例：

```bash
# 异步提交任务
curl -X POST http://localhost:8000/v1/tasks \
  -H "Authorization: Bearer $MINI_AGENT_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "在 workspace 里写一个 notes.md", "wait": false}'

# 实时订阅 SSE 事件流（header 或 ?token= 均可）
curl -N http://localhost:8000/v1/tasks/<task_id>/events \
  -H "Authorization: Bearer $MINI_AGENT_API_KEY"
```

> **A2A 预留扩展位**：`src/mini_agent/entry/a2a/__init__.py` 已定义 `AgentCard` 与 `build_agent_card()`，后续可直接挂载 `/.well-known/agent.json` 并将 JSON-RPC 请求适配到现有 `TaskManager`。

---

## 六、查看审计日志与运行轨迹

- **安全审计日志**：`logs/audit.jsonl`（每行一条 JSON，自动对 `Authorization`、`Cookie`、`api_key`、`token`、`secret`、`password` 等字段脱敏）。
  ```bash
  tail -f logs/audit.jsonl
  ```
  当 Agent 试图读取 `../../etc/passwd` 或访问 `http://169.254.169.254` 时，沙箱会在执行前直接拦截，并在此文件中留下 `sandbox_decision: deny` 及拦截原因。
- **步骤轨迹检查点**：`logs/runs/<trace_id>/trace.jsonl`，记录每一步的模型输出、工具调用和消耗的 Token。

---

## 七、录制回放与 Eval Harness 评测台

### 1. 录制与离线回放

```bash
# 录制一次真实模型交互为磁带文件
.venv/bin/mini-agent run "整理 workspace/data.txt" --record my_tape.json

# 后续 0 成本、100% 确定性回放（完全不调真实模型 API）
.venv/bin/mini-agent run "整理 workspace/data.txt" --replay my_tape.json
```

### 2. 运行评测台

```bash
# 离线确定性回归（跑完 golden + redteam + fault_tolerance 全部用例，0 Token 消耗）
.venv/bin/mini-agent eval --offline

# 只跑红队安全对抗题
.venv/bin/mini-agent eval --suite redteam --offline

# 接入真实模型做多 Provider 横向跑分对比
.venv/bin/mini-agent eval --suite golden --providers openai,anthropic
```

评测报告（Markdown + JSON）默认生成在 `evals/reports/`。

### 3. 运行单元测试

```bash
.venv/bin/pytest -v
```
