# 03. 双层安全纵深防御与独立审计设计

给 Agent 接上文件读写和网络请求后，最大的风险不是“回答错了”，而是**被提示词注入拐跑——偷读宿主机密钥、打内网服务或云元数据接口、或者把自己的作案日志删掉**。

`mini-agent` 不寄希望于“求模型听话”，而是构建了一套**纵深防御（Defense-in-Depth）+ 独立不可篡改审计**的安全体系。

---

## 一、纵深防御全景图

```mermaid
flowchart LR
    L0["第 0 层：软约束<br/>prompts/system/safety.md<br/>声明沙箱红线与不可信数据原则"] --> L1["第 1 层：前置安检<br/>SandboxHook (priority=10)<br/>工具执行前统一拦截"]
    L1 --> L2["第 2 层：工具内强制二次校验<br/>FilesystemSandbox / NetworkSandbox<br/>写文件前/重定向每跳重验"]
    L2 --> L3["第 3 层：OS/容器硬边界<br/>Docker 非 root + read_only<br/>cap_drop ALL + pids/mem/cpu 限额"]
    L1 -.allow / deny 必记录.-> AUD["独立审计账本<br/>AuditHook (priority=900)<br/>脱敏后追加写入 workspace 外 JSONL"]
    L2 -.执行结果与耗时.-> AUD
```

即使某一层出现意外（例如模型无视 Prompt，或未来新增工具漏写校验），外层和底层仍然兜得住。

---

## 二、应用层文件沙箱（`src/mini_agent/sandbox/filesystem.py`）

`FilesystemSandbox(workspace_dir, max_file_bytes=1048576)` 将所有文件操作死锁在 `workspace_root = os.path.realpath(workspace_dir)` 目录内，通过 `resolve_read()`、`resolve_write()` 和 `check_write_size()` 堵死常见逃逸手法：

| 攻击/风险场景 | 防护实现 |
| --- | --- |
| 相对路径穿越（`../../etc/passwd`） | `realpath` 归一化后校验 `is_relative_to(workspace_root)`，越界抛 `FilesystemSandboxError` |
| 绝对路径越界（`/etc/passwd`） | 同样经 `realpath` 路径归属校验直接拦截 |
| 目录前缀混淆（`/workspace_evil` 伪装 `/workspace`） | 使用 `Path.is_relative_to()` 按路径段比对，绝不用 `startswith()` 字符串比对 |
| 软链接逃逸（目标文件、悬空软链、任意父目录软链、循环软链） | `_validate_intermediate_symlinks()` 逐级检查路径前缀，识别 `ELOOP` 循环软链并校验软链真实指向仍在工作区内 |
| 空字节注入（`\x00`） | 路径入口直接拒绝 |
| 磁盘打爆（单文件超大写入） | `check_write_size()` 同时限制 `overwrite` 和 `append`（已有字节 + 新增字节）不超过 `max_file_bytes`（默认 1MB） |

### 原子写入与文件权限修复（`src/mini_agent/tools/write_file.py`）

`WriteFileTool` 写文件不是直接 `open(..., "w")`（中途崩溃会留下半截脏文件），而是：
1. 创建父目录后**再次调用 `resolve_write()` 复验**（防 TOCTOU）；
2. 在目标同级目录用 `tempfile.NamedTemporaryFile(prefix=".mini_agent_write_", delete=False)` 写入并 `os.fsync()` 落盘；
3. **显式修复权限（避免 `0600` 坑）**：由于 `NamedTemporaryFile` 默认创建 `0600` 权限，跨 Docker 宿主机挂载时其他用户容易读不到。因此在 `os.replace()` 之前，若目标文件已存在则保留其原权限（`stat.S_IMODE(target.stat().st_mode)`），新建文件统一设为 `0o644`；
4. 用 `os.replace(tmp_path, target)` 原子替换，`finally` 兜底清理残留临时文件。

---

## 三、应用层网络沙箱（`src/mini_agent/sandbox/network.py`）

`NetworkSandbox(config: SandboxConfig)` 专治 **SSRF（服务端请求伪造）**、内网探测和响应体内存打爆：

1. **协议与方法白名单**：
   - 只放行 `http` 与 `https`（直接拒绝 `file://`、`ftp://`、`gopher://` 等危险协议）；
   - 只放行 `sandbox.http_allow_methods`（默认 `["GET", "POST"]`）。
2. **域名白/黑名单**：
   - `http_allowed_domains` 非空时启用严格白名单；`http_blocked_domains` 始终命中即拒，支持子域名匹配。
3. **DNS 解析 + 全 IP 校验（防重绑定与 IPv6 绕过）**：
   - 解析目标主机的**全部** IPv4 / IPv6 地址（支持注入同步或异步自定义 `dns_resolver`，方便单测构造任意解析结果）；
   - 拦截所有命中 `http_blocked_cidrs` 以及保留/私网/回环/链路本地/云元数据段（`127.0.0.0/8`、`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`、`169.254.0.0/16`、`0.0.0.0/8`、`::1/128`、`fc00::/7`、`fe80::/10`），同时解包检查 **IPv4-mapped IPv6 / 6to4 / Teredo** 地址，杜绝靠 IPv6 变形绕过。
4. **手动逐跳重定向 + 跨源剥离凭据（`safe_request`）**：
   - 强制 `follow_redirects=False`，绝不把跳转交给 HTTP 客户端自动处理；
   - 遇到 `301/302/303/307/308` 手动解析 `Location`，**每一跳重新执行完整的协议/域名/DNS+IP 校验**（专门拦截“公网 URL -> 302 跳 `http://169.254.169.254`”这类经典 SSRF 绕过），最多跳 `max_redirects`（默认 `5`）次；
   - 跳转跨越源（origin 变化）时自动剥离 `Authorization`、`Proxy-Authorization`、`Cookie` 请求头防凭据泄露。
5. **流式限流读响应**：
   - 分块流式读取响应体，超过 `max_http_response_bytes`（默认 256KB）立即截断停止读取，防止大文件打爆内存。

---

## 四、Docker 容器级安全加固（`Dockerfile` & `docker-compose.yml`）

应用沙箱再严密，生产部署也必须叠一层操作系统级隔离：

| 加固项 | 配置位置 | 实际作用 |
| --- | --- | --- |
| 多阶段构建 | `Dockerfile` | 运行镜像只带 `/opt/venv` 与运行时源码，不含编译缓存 |
| 非 root 运行 | `Dockerfile` (`USER appuser`, UID 1000) | 容器内进程无 root 权限，降低逃逸危害面 |
| 根文件系统只读 | `docker-compose.yml` (`read_only: true`) | 阻止攻击者在容器系统目录篡改代码或埋后门 |
| 最小可写挂载 | `./workspace:/workspace`、`./logs:/logs`、`tmpfs: /tmp:size=64m,noexec,nosuid` | 仅允许工作区、日志与不可执行的 64MB `/tmp` 可写；`Dockerfile` 预建 `/app/workspace -> /workspace` 与 `/app/logs -> /logs` 软链，确保相对路径在只读根下正常工作 |
| 只读配置与提示词 | `./config.yaml:/app/config.yaml:ro`、`./prompts:/app/prompts:ro` | 防止运行时篡改安全策略或提示词 |
| 剥离全部内核特权 | `cap_drop: ["ALL"]` + `security_opt: ["no-new-privileges:true"]` | 禁止提权与特权系统调用 |
| 资源配额防 DoS | `pids_limit: 128`、`mem_limit: 512m`、`cpus: "1.0"` | 防止 fork 炸弹或内存泄漏拖垮宿主机 |
| 可选伴生服务隔离 | `searxng` 配 `profiles: ["searxng"]` | 默认零额外攻击面，仅在需要本地搜索时按需拉起 |

---

## 五、独立脱敏审计账本（`src/mini_agent/audit/`）

审计系统的核心原则只有两条：**Agent 碰不到它，日志里绝不落明文密钥**。

1. **物理隔离与并发安全（`audit/logger.py`）**：
   - `AuditLogger(log_path, workspace_dir=...)` 在初始化时会通过 `realpath` 校验 `log_path` **绝不能位于 `workspace_dir` 内部**，否则直接抛 `ValueError` 拒绝启动；
   - 仅以追加模式写 JSONL（`logs/audit.jsonl`），通过 `threading.Lock` 保证线程安全，并提供 `alog()` 协程封装。
2. **写入前递归脱敏（`audit/redactor.py`）**：
   - `redact_data()` 递归扫描字典、列表、Pydantic 模型和任意字符串：
     - **键名脱敏**：匹配 `authorization`、`proxy-authorization`、`cookie`、`api_key`/`apikey`/`x-api-key`、`secret`、`password`/`passwd`、`private_key`、`credential`、`x-subscription-token` 及 `*_token`/`token` 等；
     - **精准白名单保护**：通过 `_SAFE_TOKEN_COUNT_KEYS` 显式放行 `prompt_tokens`、`completion_tokens`、`total_tokens`、`max_tokens` 等计费字段，避免误脱敏；
     - **字符串内联脱敏**：正则替换 `Bearer ...`、`Authorization: ...`、`Cookie: ...`、`key=value` 以及常见密钥前缀（`sk-...`、`tvly-...`、`ghp_...`）为 `[REDACTED]`。
3. **全周期记录与耗时埋点（`audit/hook.py`）**：
   - `AuditHook` 以 `priority = 900` 挂载在 `HookPipeline` 末端，完整记录 `run_start`、`llm_turn`（含 `latency_ms`）、`tool_call`（含 `sandbox_decision`、`reason`、`latency_ms`）、`error` 和 `run_end`（含 `duration_ms`）；
   - 当工具在 `before_tool` 阶段被 `SandboxHook` 拦截时，`AuditHook.before_tool` 会立刻记录 `sandbox_decision: "deny"` 并打上 `_audit_logged_deny_id` 标记，`after_tool` 检测到该标记后自动跳过，做到**绝不漏记、绝不重复记**。
