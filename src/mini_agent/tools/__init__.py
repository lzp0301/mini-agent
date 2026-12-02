"""Unified tool abstractions, registry, and minimal built-in tools."""

from mini_agent.tools.base import Tool, ToolProvider, ToolSpec
from mini_agent.tools.builtin import (
    BuiltinToolProvider,
    abuild_default_registry,
    build_default_registry,
    create_search_backend,
)
from mini_agent.tools.http_request import HTTPRequestArgs, HTTPRequestTool
from mini_agent.tools.mcp import MCPToolAdapter, MCPToolProvider, build_mcp_providers
from mini_agent.tools.read_file import ReadFileArgs, ReadFileTool
from mini_agent.tools.registry import ToolRegistry
from mini_agent.tools.web_search import (
    BraveSearchBackend,
    SearchBackend,
    SearchResult,
    SearXNGSearchBackend,
    TavilySearchBackend,
    WebSearchArgs,
    WebSearchTool,
)
from mini_agent.tools.write_file import WriteFileArgs, WriteFileTool

__all__ = [
    "BraveSearchBackend",
    "BuiltinToolProvider",
    "HTTPRequestArgs",
    "HTTPRequestTool",
    "MCPToolAdapter",
    "MCPToolProvider",
    "ReadFileArgs",
    "ReadFileTool",
    "SearchBackend",
    "SearchResult",
    "SearXNGSearchBackend",
    "TavilySearchBackend",
    "Tool",
    "ToolProvider",
    "ToolRegistry",
    "ToolSpec",
    "WebSearchArgs",
    "WebSearchTool",
    "WriteFileArgs",
    "WriteFileTool",
    "abuild_default_registry",
    "build_default_registry",
    "build_mcp_providers",
    "create_search_backend",
]
