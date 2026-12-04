"""FastAPI HTTP API 入口：提供健康检查、任务提交/查询/取消与 SSE 实时事件流。"""

from __future__ import annotations

import hmac
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from mini_agent.app import AgentRuntime, build_runtime
from mini_agent.config import AppConfig
from mini_agent.core.models import TaskRun
from mini_agent.entry.task_manager import TaskManager
from mini_agent.providers.base import LLMProvider
from mini_agent.sandbox.exceptions import SandboxViolationError

_STATIC_INDEX_PATH = Path(__file__).resolve().parent / "static" / "index.html"
_MAX_PREVIEW_BYTES = 131072  # 128 KiB preview cap to prevent memory blow-up

# Paths served without an API key. Only the static UI shell and the health probe:
# neither reveals internal structure, and the UI itself asks the operator for a key.
# /docs, /openapi.json and /redoc are deliberately NOT public (they leak the full
# internal API surface), and everything under /v1 requires a key.
_PUBLIC_GET_PATHS = frozenset({"/", "/health"})

# The single endpoint allowed to authenticate via query string (see _candidate_keys).
# This regex matches /v1/tasks/{task_id}/events exactly, disallowing path traversal
# or spurious segments. [^/]+ ensures the task_id contains no slashes.
# 注意：Starlette middleware 阶段 request.url.path 是原始未解码路径，
# %2F 保持为字面字符串，不会被 [^/]+ 匹配为真实斜杠。
# 若未来改用 request.path_params 或先解码，必须额外校验 task_id 不含 / 或 ..
_SSE_EVENTS_PATH_RE = re.compile(r"^/v1/tasks/[^/]+/events$")

_UNAUTHORIZED_DETAIL = "Unauthorized"


def _bearer_token(header_value: str | None) -> str | None:
    """Return the token of an ``Authorization: Bearer <token>`` header, else None."""
    if not header_value:
        return None
    scheme, separator, value = header_value.partition(" ")
    if not separator or scheme.strip().lower() != "bearer":
        return None
    token = value.strip()
    return token or None


def _candidate_keys(request: Request) -> list[str]:
    """Collect every key the caller presented, in precedence order.

    Order: ``Authorization: Bearer`` -> ``X-API-Key`` -> ``?token=`` (SSE only).
    All candidates are kept (instead of short-circuiting on the first present one)
    so that "any presented credential matching" is enough to pass.
    """
    candidates: list[str] = []

    bearer = _bearer_token(request.headers.get("authorization"))
    if bearer is not None:
        candidates.append(bearer)

    api_key_header = (request.headers.get("x-api-key") or "").strip()
    if api_key_header:
        candidates.append(api_key_header)

    # Browser EventSource cannot set request headers, so the SSE endpoint alone
    # accepts the key as a query parameter. Tradeoff: the key can land in proxy
    # access logs / browser history / Referer chains. It is scoped to one path and
    # one method to keep that exposure as small as possible.
    if request.method == "GET" and _SSE_EVENTS_PATH_RE.match(request.url.path):
        token = (request.query_params.get("token") or "").strip()
        if token:
            candidates.append(token)

    return candidates


def _keys_match(candidates: list[str], configured: list[str]) -> bool:
    """Constant-time comparison of every presented key against every configured key."""
    if not candidates or not configured:
        return False
    matched = False
    # Compare all pairs without early exit so timing does not reveal which key matched.
    for candidate in candidates:
        candidate_bytes = candidate.encode("utf-8")
        for key in configured:
            if hmac.compare_digest(candidate_bytes, key.encode("utf-8")):
                matched = True
    return matched


class CreateTaskRequest(BaseModel):
    """POST /v1/tasks 请求体。"""

    prompt: str = Field(..., min_length=1, description="要执行的任务提示词")
    provider: str | None = Field(default=None, description="可选，覆盖默认模型 Provider")
    system_append: str | None = Field(default=None, description="可选，追加到系统提示词末尾的指令")
    wait: bool = Field(default=False, description="是否等待任务完成后再返回")


class HealthResponse(BaseModel):
    """GET /health 响应体。"""

    status: str = "ok"
    default_provider: str
    tools: list[str] = Field(default_factory=list)


class ProviderMeta(BaseModel):
    """GET /v1/meta 中的安全 Provider 摘要（绝不包含密钥或敏感环境变量）。"""

    name: str
    type: str
    model: str


class MetaResponse(BaseModel):
    """GET /v1/meta 响应体，供浏览器对话页展示与切换模型。"""

    default_provider: str
    providers: list[ProviderMeta] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)


def create_app(
    config_path: str | Path = "config.yaml",
    *,
    runtime: AgentRuntime | None = None,
    config: AppConfig | None = None,
    provider_override: str | None = None,
    llm_provider_instance: LLMProvider | None = None,
    record_path: str | Path | None = None,
    replay_path: str | Path | None = None,
) -> FastAPI:
    """FastAPI 应用工厂函数。

    支持外部直接注入 ``runtime``、``llm_provider_instance`` 或 ``replay_path``，
    便于在单测（``TestClient``）中实现 0 网络依赖的确定性测试。
    """
    rt = runtime or build_runtime(
        config_path=config_path,
        provider_override=provider_override,
        llm_provider_instance=llm_provider_instance,
        record_path=record_path,
        replay_path=replay_path,
        config=config,
    )
    security = rt.config.security
    if security.require_auth and not security.api_keys:
        raise RuntimeError(
            "Refusing to start: security.require_auth is true but no API key is configured. "
            "Set the MINI_AGENT_API_KEY environment variable (generate one with "
            "`openssl rand -hex 32`), or list keys under `security.api_keys` in config.yaml. "
            "For local development only, you may explicitly set `security.require_auth: false` "
            "to run without authentication."
        )
    task_manager = TaskManager(rt)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await rt.aconnect_mcp()
        try:
            yield
        finally:
            try:
                await task_manager.shutdown()
            finally:
                await rt.aclose()

    app = FastAPI(
        title="mini-agent",
        description="轻量、安全、可观测、可评测的极简通用 AI Agent API",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.runtime = rt
    app.state.task_manager = task_manager

    if security.require_auth:
        allowed_keys = list(security.api_keys)

        @app.middleware("http")
        async def require_api_key(request: Request, call_next: Any) -> Any:
            """单点鉴权：覆盖所有路由（含未来新增），避免逐路由 Depends 漏配。

            公开路径只有 ``GET /``（静态 UI 外壳）与 ``GET /health``（探针）；
            ``/docs``、``/openapi.json``、``/redoc`` 一律需要 key。
            失败响应恒为 401 + 固定 ``detail``，不回显收到的 key、不区分哪个 key
            错误、也不暴露配置了几个 key。
            """
            path = request.url.path
            if request.method == "GET" and path in _PUBLIC_GET_PATHS:
                return await call_next(request)

            if not _keys_match(_candidate_keys(request), allowed_keys):
                return JSONResponse(
                    status_code=401,
                    content={"detail": _UNAUTHORIZED_DETAIL},
                    headers={"WWW-Authenticate": "Bearer"},
                )
            return await call_next(request)

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def index() -> HTMLResponse:
        if not _STATIC_INDEX_PATH.is_file():
            raise HTTPException(status_code=404, detail="Web UI asset not found")
        return HTMLResponse(
            content=_STATIC_INDEX_PATH.read_text(encoding="utf-8"),
            media_type="text/html; charset=utf-8",
        )

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        tool_names = [spec.name for spec in rt.tool_registry.list_specs()]
        return HealthResponse(
            status="ok",
            default_provider=rt.provider_name,
            tools=tool_names,
        )

    @app.get("/v1/meta", response_model=MetaResponse)
    async def meta() -> MetaResponse:
        providers = [
            ProviderMeta(name=name, type=cfg.type, model=cfg.model)
            for name, cfg in rt.config.providers.items()
        ]
        tool_names = [spec.name for spec in rt.tool_registry.list_specs()]
        return MetaResponse(
            default_provider=rt.provider_name,
            providers=providers,
            tools=tool_names,
        )

    @app.get("/v1/workspace/files/{file_path:path}", response_class=PlainTextResponse)
    async def read_workspace_file(file_path: str) -> PlainTextResponse:
        if not file_path or not file_path.strip():
            raise HTTPException(status_code=403, detail="Empty file path is not allowed")
        try:
            target = rt.fs_sandbox.resolve_read(file_path)
        except SandboxViolationError as exc:
            raise HTTPException(status_code=403, detail=exc.reason) from exc

        if not target.exists() or not target.is_file():
            raise HTTPException(status_code=404, detail=f"File not found: {file_path}")

        max_bytes = min(max(rt.config.tools.max_read_bytes, _MAX_PREVIEW_BYTES), _MAX_PREVIEW_BYTES)
        try:
            with target.open("rb") as fh:
                raw = fh.read(max_bytes + 1)
        except OSError as exc:
            raise HTTPException(status_code=404, detail=f"Unable to read file: {file_path}") from exc

        truncated = len(raw) > max_bytes
        text = raw[:max_bytes].decode("utf-8", errors="replace")
        if truncated:
            text += f"\n\n... [文件过大，预览已截断至前 {max_bytes} 字节]"

        return PlainTextResponse(
            content=text,
            media_type="text/plain; charset=utf-8",
            headers={"X-Content-Type-Options": "nosniff"},
        )

    @app.post("/v1/tasks", response_model=TaskRun)
    async def create_task(req: CreateTaskRequest) -> TaskRun:
        # system_append is a privileged capability: reject it unless explicitly enabled.
        # An empty/whitespace-only value is harmless (PromptAssembler ignores it),
        # so only non-blank payloads count as an attempt to alter the prompt.
        if (
            req.system_append is not None
            and req.system_append.strip()
            and not rt.config.security.allow_api_system_append
        ):
            raise HTTPException(
                status_code=403,
                detail=(
                    "system_append is disabled. Set security.allow_api_system_append=true "
                    "in config.yaml to enable it for trusted callers."
                ),
            )
        # Provider override selects model AND base_url, so it is privileged — but
        # naming the *default* provider grants nothing (it is what every caller
        # gets anyway), and the built-in UI always sends it. Only a real switch
        # to a different provider is gated.
        selecting_other_provider = (
            req.provider is not None
            and req.provider != rt.provider_name
        )
        if selecting_other_provider and not rt.config.security.allow_api_provider_override:
            raise HTTPException(
                status_code=403,
                detail=(
                    "provider override is disabled. Set security.allow_api_provider_override=true "
                    "in config.yaml to let callers choose the provider."
                ),
            )
        try:
            return await task_manager.submit(
                prompt=req.prompt,
                provider=req.provider,
                system_append=req.system_append,
                wait=req.wait,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/tasks/{task_id}", response_model=TaskRun)
    async def get_task(task_id: str) -> TaskRun:
        run = task_manager.get(task_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Task not found: {task_id}")
        return run

    @app.get("/v1/tasks/{task_id}/events")
    async def stream_task_events(task_id: str) -> StreamingResponse:
        if task_manager.get(task_id) is None:
            raise HTTPException(status_code=404, detail=f"Task not found: {task_id}")

        async def _sse_generator() -> AsyncIterator[str]:
            async for event in task_manager.subscribe(task_id):
                data = event.model_dump_json()
                yield f"event: {event.event_type}\ndata: {data}\n\n"

        return StreamingResponse(
            _sse_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/v1/tasks/{task_id}/cancel", response_model=TaskRun)
    async def cancel_task(task_id: str) -> TaskRun:
        run = task_manager.cancel(task_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Task not found: {task_id}")
        updated = await task_manager.wait_for(task_id, timeout=0.2)
        return updated or run

    return app


__all__ = [
    "CreateTaskRequest",
    "HealthResponse",
    "MetaResponse",
    "ProviderMeta",
    "create_app",
]
