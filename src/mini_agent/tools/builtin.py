"""Built-in tool provider and default ToolRegistry factory."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import httpx

from mini_agent.sandbox.filesystem import FilesystemSandbox
from mini_agent.sandbox.network import NetworkSandbox
from mini_agent.tools.base import Tool, ToolProvider
from mini_agent.tools.http_request import HTTPRequestTool
from mini_agent.tools.read_file import ReadFileTool
from mini_agent.tools.registry import ToolRegistry
from mini_agent.tools.web_search import (
    BraveSearchBackend,
    SearchBackend,
    SearXNGSearchBackend,
    TavilySearchBackend,
    WebSearchTool,
)
from mini_agent.tools.write_file import WriteFileTool

if TYPE_CHECKING:
    from mini_agent.config import AppConfig, WebSearchConfig


def create_search_backend(
    ws_config: WebSearchConfig,
    *,
    timeout: float = 10.0,
    client: httpx.AsyncClient | None = None,
) -> SearchBackend | None:
    """Instantiate the configured search backend ONLY if enabled and ready."""
    if not ws_config.enabled:
        return None

    provider = ws_config.provider
    if provider == "searxng":
        url = (ws_config.searxng_url or "").strip()
        if not url:
            return None
        return SearXNGSearchBackend(base_url=url, timeout=timeout, client=client)

    if provider == "tavily":
        api_key = os.environ.get(ws_config.api_key_env, "").strip()
        if not api_key:
            return None
        return TavilySearchBackend(api_key=api_key, timeout=timeout, client=client)

    if provider == "brave":
        api_key = os.environ.get(ws_config.api_key_env, "").strip()
        if not api_key:
            return None
        return BraveSearchBackend(api_key=api_key, timeout=timeout, client=client)

    return None


class BuiltinToolProvider(ToolProvider):
    """Provides the minimal built-in tools; conditionally includes web_search when enabled & configured."""

    source_name = "builtin"

    def __init__(
        self,
        config: AppConfig,
        fs_sandbox: FilesystemSandbox,
        net_sandbox: NetworkSandbox,
        *,
        http_client: httpx.AsyncClient | None = None,
        search_backend: SearchBackend | None = None,
    ) -> None:
        self.config = config
        self.fs_sandbox = fs_sandbox
        self.net_sandbox = net_sandbox
        self.http_client = http_client
        self._search_backend_override = search_backend

    def build_tools(self) -> list[Tool]:
        tools_cfg = self.config.tools
        tools: list[Tool] = [
            ReadFileTool(
                fs_sandbox=self.fs_sandbox,
                max_read_bytes=tools_cfg.max_read_bytes,
            ),
            WriteFileTool(
                fs_sandbox=self.fs_sandbox,
                max_write_bytes=tools_cfg.max_write_bytes,
            ),
            HTTPRequestTool(
                net_sandbox=self.net_sandbox,
                timeout_seconds=tools_cfg.http_timeout_seconds,
                max_response_bytes=tools_cfg.max_http_response_bytes,
                client=self.http_client,
            ),
        ]

        # Only register web_search when explicitly enabled AND its backend config is ready
        if tools_cfg.web_search.enabled:
            backend = self._search_backend_override or create_search_backend(
                tools_cfg.web_search,
                timeout=tools_cfg.http_timeout_seconds,
                client=self.http_client,
            )
            if backend is not None:
                tools.append(
                    WebSearchTool(
                        backend=backend,
                        default_max_results=tools_cfg.web_search.max_results,
                    )
                )

        return tools

    async def list_tools(self) -> list[Tool]:
        return self.build_tools()


def build_default_registry(
    config: AppConfig,
    fs_sandbox: FilesystemSandbox,
    net_sandbox: NetworkSandbox,
    *,
    http_client: httpx.AsyncClient | None = None,
    search_backend: SearchBackend | None = None,
) -> ToolRegistry:
    """Build a `ToolRegistry` populated with the built-in tools (synchronous factory)."""
    provider = BuiltinToolProvider(
        config=config,
        fs_sandbox=fs_sandbox,
        net_sandbox=net_sandbox,
        http_client=http_client,
        search_backend=search_backend,
    )
    registry = ToolRegistry()
    for tool in provider.build_tools():
        registry.register(tool)
    return registry


async def abuild_default_registry(
    config: AppConfig,
    fs_sandbox: FilesystemSandbox,
    net_sandbox: NetworkSandbox,
    *,
    extra_providers: list[ToolProvider] | None = None,
    http_client: httpx.AsyncClient | None = None,
    search_backend: SearchBackend | None = None,
) -> ToolRegistry:
    """Async factory that registers built-in tools plus any additional ToolProviders (e.g. MCP)."""
    provider = BuiltinToolProvider(
        config=config,
        fs_sandbox=fs_sandbox,
        net_sandbox=net_sandbox,
        http_client=http_client,
        search_backend=search_backend,
    )
    registry = ToolRegistry()
    await registry.register_provider(provider)
    for extra in extra_providers or []:
        await registry.register_provider(extra)
    return registry
