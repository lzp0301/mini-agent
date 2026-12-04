"""MCP (Model Context Protocol) tool adapter and provider (stdio & Streamable HTTP)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, ValidationError

from mini_agent.core.models import ToolResult
from mini_agent.sandbox.network import NetworkSandbox
from mini_agent.tools.base import Tool, ToolProvider

if TYPE_CHECKING:
    from mini_agent.config import AppConfig, MCPServerConfig

logger = logging.getLogger(__name__)

# Minimal baseline environment variables safe to inherit by stdio MCP subprocesses.
# Full os.environ is intentionally NEVER forwarded to prevent secret leakage.
_STDIO_BASE_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "SYSTEMROOT",
    "PATHEXT",
)

_DEFAULT_EMPTY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {},
}

MCPToolCaller = Callable[[str, dict[str, Any]], Awaitable[Any]]


class _PassthroughArgs(BaseModel):
    """Permissive placeholder args model for MCPToolAdapter."""

    model_config = ConfigDict(extra="allow")


def _build_stdio_env(env_passthrough: Sequence[str]) -> dict[str, str]:
    """Build a minimal environment dictionary for a stdio MCP subprocess.

    Includes only basic system variables plus explicitly whitelisted keys from
    ``env_passthrough`` that exist in ``os.environ``.
    """
    env: dict[str, str] = {}
    for key in _STDIO_BASE_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val

    for raw_key in env_passthrough:
        key = raw_key.strip()
        if not key:
            continue
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    return env


def _resolve_headers_from_env(headers_env: dict[str, str]) -> dict[str, str]:
    """Resolve HTTP headers from environment variable names without hardcoding secrets."""
    resolved: dict[str, str] = {}
    for header_name, env_var in headers_env.items():
        clean_header = header_name.strip()
        clean_env = env_var.strip()
        if not clean_header or not clean_env:
            continue
        val = os.environ.get(clean_env)
        if val:
            resolved[clean_header] = val
        else:
            logger.warning(
                "MCP header '%s' skipped because environment variable '%s' is not set or empty",
                clean_header,
                clean_env,
            )
    return resolved


def _get_field(obj: Any, *names: str, default: Any = None) -> Any:
    """Safely read an attribute or dict key trying multiple candidate names (v1/v2 compat)."""
    if isinstance(obj, dict):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return default
    for name in names:
        val = getattr(obj, name, None)
        if val is not None:
            return val
    return default


def _format_content_block(block: Any) -> str:
    """Safely convert a single MCP content block into readable text."""
    block_type = _get_field(block, "type")

    if block_type == "text":
        return str(_get_field(block, "text", default=""))

    if block_type == "image":
        mime = _get_field(block, "mime_type", "mimeType", default="image/*")
        data = _get_field(block, "data", default="")
        return f"[image: {mime}, {len(str(data))} base64 chars]"

    if block_type == "audio":
        mime = _get_field(block, "mime_type", "mimeType", default="audio/*")
        data = _get_field(block, "data", default="")
        return f"[audio: {mime}, {len(str(data))} base64 chars]"

    if block_type == "resource_link":
        uri = _get_field(block, "uri", default="")
        name = _get_field(block, "name", default="")
        desc = _get_field(block, "description", default="")
        label = name or uri or "resource"
        suffix = f" - {desc}" if desc else ""
        return f"[resource_link: {label} ({uri}){suffix}]"

    if block_type == "resource":
        resource = _get_field(block, "resource")
        if resource is not None:
            uri = _get_field(resource, "uri", default="")
            text = _get_field(resource, "text")
            if text is not None:
                return f"[resource: {uri}]\n{text}" if uri else str(text)
            blob = _get_field(resource, "blob")
            if blob is not None:
                mime = _get_field(
                    resource, "mime_type", "mimeType", default="application/octet-stream"
                )
                return f"[resource blob: {uri or 'unknown'}, {mime}, {len(str(blob))} base64 chars]"
            return str(resource)

    # Generic fallback for unknown block types or raw dicts/strings
    text_val = _get_field(block, "text")
    if text_val is not None:
        return str(text_val)
    if isinstance(block, dict):
        return json.dumps(block, ensure_ascii=False)
    if hasattr(block, "model_dump"):
        return json.dumps(block.model_dump(exclude_none=True), ensure_ascii=False)
    return str(block)


def _format_mcp_result(result: Any) -> str:
    """Convert an MCP CallToolResult (content blocks / structured content) into text."""
    if isinstance(result, str):
        return result

    parts: list[str] = []
    content = _get_field(result, "content")
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, (list, tuple)):
        for block in content:
            parts.append(_format_content_block(block))

    if not parts:
        structured = _get_field(result, "structured_content", "structuredContent")
        if structured is not None:
            try:
                parts.append(json.dumps(structured, ensure_ascii=False))
            except TypeError:
                parts.append(str(structured))

    return "\n".join(parts)


class MCPToolAdapter(Tool):
    """Wraps a single MCP server tool descriptor as a standard mini-agent ``Tool``."""

    args_model = _PassthroughArgs

    def __init__(
        self,
        server_name: str,
        raw_name: str,
        description: str,
        schema: dict[str, Any] | None,
        caller: MCPToolCaller | Any,
        timeout_seconds: float = 15.0,
        tool_name_prefix: bool = True,
    ) -> None:
        self.server_name = server_name
        self.raw_name = raw_name
        self.tool_name_prefix = tool_name_prefix
        self.name = f"{server_name}__{raw_name}" if tool_name_prefix else raw_name
        self.description = (
            description.strip()
            if isinstance(description, str) and description.strip()
            else f"MCP tool '{raw_name}' provided by server '{server_name}'."
        )
        self.source = f"mcp:{server_name}"
        self.timeout_seconds = timeout_seconds
        self._caller = caller
        self._schema: dict[str, Any] = (
            dict(schema)
            if isinstance(schema, dict) and len(schema) > 0
            else dict(_DEFAULT_EMPTY_SCHEMA)
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        """Return the original MCP JSON Schema (or an empty object schema fallback)."""
        return dict(self._schema)

    def validate_args(self, arguments: dict[str, Any]) -> dict[str, Any]:  # type: ignore[override]
        """Validate that raw MCP tool arguments form a JSON-object dict."""
        if not isinstance(arguments, dict):
            raise ValueError(
                f"Arguments for MCP tool '{self.name}' must be a dict, got {type(arguments).__name__}"
            )
        return dict(arguments)

    async def _invoke_caller(self, arguments: dict[str, Any]) -> Any:
        if callable(self._caller):
            return await self._caller(self.raw_name, arguments)
        if hasattr(self._caller, "call_tool"):
            return await self._caller.call_tool(self.raw_name, arguments)
        raise TypeError(
            f"MCPToolAdapter caller must be an async callable or expose 'call_tool', "
            f"got {type(self._caller).__name__}"
        )

    async def run(self, args: Any) -> ToolResult:
        """Invoke the remote MCP tool with timeout protection and safe error conversion."""
        if isinstance(args, BaseModel):
            call_args = args.model_dump()
        elif isinstance(args, dict):
            call_args = dict(args)
        else:
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=(
                    f"Invalid arguments for tool '{self.name}': "
                    f"expected dict, got {type(args).__name__}"
                ),
                is_error=True,
                metadata={"error_type": "validation_error", "server": self.server_name},
            )

        try:
            mcp_result = await asyncio.wait_for(
                self._invoke_caller(call_args),
                timeout=self.timeout_seconds,
            )
        except TimeoutError:
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=(
                    f"MCP tool '{self.name}' timed out after {self.timeout_seconds}s"
                ),
                is_error=True,
                metadata={
                    "error_type": "timeout",
                    "server": self.server_name,
                    "raw_tool": self.raw_name,
                    "timeout_seconds": self.timeout_seconds,
                },
            )
        except Exception as exc:
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=f"MCP tool '{self.name}' failed: {exc}",
                is_error=True,
                metadata={
                    "error_type": type(exc).__name__,
                    "server": self.server_name,
                    "raw_tool": self.raw_name,
                },
            )

        is_error = bool(
            _get_field(mcp_result, "is_error", "isError", default=False)
        )
        content = _format_mcp_result(mcp_result)
        if is_error and not content:
            content = f"MCP tool '{self.name}' returned an error."

        return ToolResult(
            tool_call_id="",
            name=self.name,
            content=content,
            is_error=is_error,
            metadata={
                "server": self.server_name,
                "raw_tool": self.raw_name,
                "source": self.source,
            },
        )

    async def execute(
        self,
        arguments: dict[str, Any] | None = None,
        *,
        tool_call_id: str = "",
        **kwargs: Any,
    ) -> ToolResult:
        """Validate arguments and execute the MCP tool, never raising host-crashing errors."""
        if arguments is not None and not isinstance(arguments, dict):
            return ToolResult(
                tool_call_id=tool_call_id,
                name=self.name,
                content=(
                    f"Invalid arguments for tool '{self.name}': "
                    f"expected dict, got {type(arguments).__name__}"
                ),
                is_error=True,
                metadata={"error_type": "validation_error", "server": self.server_name},
            )

        raw_args: dict[str, Any] = {}
        if arguments is not None:
            raw_args.update(arguments)
        if kwargs:
            raw_args.update(kwargs)

        try:
            parsed = self.validate_args(raw_args)
        except (ValidationError, ValueError, TypeError) as exc:
            return ToolResult(
                tool_call_id=tool_call_id,
                name=self.name,
                content=f"Invalid arguments for tool '{self.name}': {exc}",
                is_error=True,
                metadata={"error_type": "validation_error", "server": self.server_name},
            )

        result = await self.run(parsed)
        if tool_call_id and not result.tool_call_id:
            result = result.model_copy(update={"tool_call_id": tool_call_id})
        if not result.name:
            result = result.model_copy(update={"name": self.name})
        return result


class MCPToolProvider(ToolProvider):
    """Dynamic ``ToolProvider`` backed by an MCP server (``stdio`` or ``streamable_http``)."""

    def __init__(
        self,
        server_config: MCPServerConfig,
        *,
        net_sandbox: NetworkSandbox | None = None,
    ) -> None:
        self.server_config = server_config
        self.net_sandbox = net_sandbox
        self.source_name = f"mcp:{server_config.name}"
        self._exit_stack: AsyncExitStack | None = None
        self._session: Any | None = None
        self._connected: bool = False
        self._lock = asyncio.Lock()

    @property
    def is_connected(self) -> bool:
        """Return whether an active MCP ClientSession is currently open."""
        return self._connected and self._session is not None

    async def __aenter__(self) -> MCPToolProvider:
        await self.connect()
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.aclose()

    async def connect(self) -> None:
        """Establish and initialize the MCP ClientSession (idempotent).

        Lazily imports the ``mcp`` SDK so deployments without MCP incur zero import
        overhead. Cleans up any partially acquired resources on failure.
        """
        async with self._lock:
            if self._connected and self._session is not None:
                return

            try:
                from mcp import ClientSession
            except ImportError as exc:
                raise RuntimeError(
                    "The 'mcp' package is required to connect MCPToolProvider. "
                    "Install it with: pip install 'mcp>=1.2'"
                ) from exc

            stack = AsyncExitStack()
            try:
                transport = self.server_config.transport
                if transport == "stdio":
                    command = (self.server_config.command or "").strip()
                    if not command:
                        raise ValueError(
                            f"MCP stdio server '{self.server_config.name}' requires a non-empty 'command'"
                        )
                    from mcp.client.stdio import StdioServerParameters, stdio_client

                    minimal_env = _build_stdio_env(self.server_config.env_passthrough)
                    params = StdioServerParameters(
                        command=command,
                        args=list(self.server_config.args),
                        env=minimal_env,
                        cwd=self.server_config.cwd,
                    )
                    streams = await stack.enter_async_context(stdio_client(params))
                    read_stream, write_stream = streams[0], streams[1]

                elif transport == "streamable_http":
                    url = (self.server_config.url or "").strip()
                    if not url:
                        raise ValueError(
                            f"MCP streamable_http server '{self.server_config.name}' requires a non-empty 'url'"
                        )

                    if not self.server_config.allow_private_network:
                        sandbox = self.net_sandbox
                        if sandbox is None:
                            from mini_agent.config import SandboxConfig

                            sandbox = NetworkSandbox(SandboxConfig())
                        await sandbox.validate_url(url)

                    headers = _resolve_headers_from_env(self.server_config.headers_env)
                    import mcp.client.streamable_http as streamable_http_mod

                    if hasattr(streamable_http_mod, "streamable_http_client"):
                        import httpx2

                        http_timeout = httpx2.Timeout(
                            self.server_config.timeout_seconds,
                            read=max(self.server_config.timeout_seconds, 300.0),
                        )
                        http_client = await stack.enter_async_context(
                            streamable_http_mod.create_mcp_http_client(
                                headers=headers or None,
                                timeout=http_timeout,
                            )
                        )
                        streams = await stack.enter_async_context(
                            streamable_http_mod.streamable_http_client(
                                url,
                                http_client=http_client,
                            )
                        )
                    elif hasattr(streamable_http_mod, "streamablehttp_client"):
                        timeout_sec = self.server_config.timeout_seconds

                        def _safe_httpx_client_factory(
                            headers: dict[str, str] | None = None,
                            timeout: Any = None,
                            auth: Any = None,
                        ) -> Any:
                            import httpx

                            return httpx.AsyncClient(
                                headers=headers,
                                timeout=timeout or timeout_sec,
                                auth=auth,
                                follow_redirects=False,
                            )

                        streams = await stack.enter_async_context(
                            streamable_http_mod.streamablehttp_client(
                                url,
                                headers=headers or None,
                                timeout=timeout_sec,
                                httpx_client_factory=_safe_httpx_client_factory,
                            )
                        )
                    else:
                        raise RuntimeError(
                            "Installed 'mcp' SDK does not provide streamable_http_client "
                            "or streamablehttp_client"
                        )
                    read_stream, write_stream = streams[0], streams[1]

                else:
                    raise ValueError(f"Unsupported MCP transport: {transport!r}")

                session = await stack.enter_async_context(
                    ClientSession(read_stream, write_stream)
                )
                await asyncio.wait_for(
                    session.initialize(),
                    timeout=self.server_config.timeout_seconds,
                )
            except BaseException:
                await stack.aclose()
                raise

            self._exit_stack = stack
            self._session = session
            self._connected = True

    async def list_tools(self) -> list[Tool]:
        """Discover MCP tools, apply allowed/denied filters, and wrap as ``MCPToolAdapter``."""
        if not self._connected or self._session is None:
            await self.connect()

        async with self._lock:
            session = self._session
        if session is None:
            raise RuntimeError(
                f"MCP provider '{self.server_config.name}' is not connected"
            )

        response = await asyncio.wait_for(
            session.list_tools(),
            timeout=self.server_config.timeout_seconds,
        )
        raw_tools = getattr(response, "tools", None) or []

        allowed = set(self.server_config.allowed_tools)
        denied = set(self.server_config.denied_tools)

        # Fail-closed: if allowed_tools is empty (and no wildcard), register nothing.
        # Operators must list tools explicitly or use ["*"] to opt into all.
        wildcard = "*" in allowed
        effective_allow = allowed - {"*"}

        adapters: list[Tool] = []
        for mcp_tool in raw_tools:
            raw_name = str(getattr(mcp_tool, "name", "")).strip()
            if not raw_name:
                continue
            # Deny list always wins
            if raw_name in denied:
                continue
            # If no wildcard, require explicit allowlist entry
            if not wildcard and raw_name not in effective_allow:
                continue

            description = str(getattr(mcp_tool, "description", None) or "")
            schema = _get_field(mcp_tool, "input_schema", "inputSchema")
            adapters.append(
                MCPToolAdapter(
                    server_name=self.server_config.name,
                    raw_name=raw_name,
                    description=description,
                    schema=schema if isinstance(schema, dict) else None,
                    caller=session,
                    timeout_seconds=self.server_config.timeout_seconds,
                    tool_name_prefix=self.server_config.tool_name_prefix,
                )
            )
        return adapters

    async def aclose(self) -> None:
        """Idempotently close the MCP session and underlying transport resources."""
        async with self._lock:
            stack = self._exit_stack
            self._exit_stack = None
            self._session = None
            self._connected = False
            if stack is not None:
                await stack.aclose()


def build_mcp_providers(
    config: AppConfig,
    *,
    net_sandbox: NetworkSandbox | None = None,
) -> list[MCPToolProvider]:
    """Build ``MCPToolProvider`` instances for all enabled MCP servers in ``config.mcp``."""
    return [
        MCPToolProvider(server_cfg, net_sandbox=net_sandbox)
        for server_cfg in config.mcp.servers
        if server_cfg.enabled
    ]


__all__ = [
    "MCPToolAdapter",
    "MCPToolProvider",
    "build_mcp_providers",
]
