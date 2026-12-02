"""FastAPI HTTP API 入口：提供健康检查、任务提交/查询/取消与 SSE 实时事件流。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from mini_agent.app import AgentRuntime, build_runtime
from mini_agent.config import AppConfig
from mini_agent.core.models import TaskRun
from mini_agent.entry.task_manager import TaskManager
from mini_agent.providers.base import LLMProvider
from mini_agent.sandbox.exceptions import SandboxViolationError

_STATIC_INDEX_PATH = Path(__file__).resolve().parent / "static" / "index.html"
_MAX_PREVIEW_BYTES = 131072  # 128 KiB preview cap to prevent memory blow-up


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
