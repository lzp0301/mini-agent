"""Central tool registry supporting direct registration and async ToolProviders (MCP-ready)."""

from __future__ import annotations

from typing import Any

from mini_agent.tools.base import Tool, ToolProvider, ToolSpec


class ToolRegistry:
    """Manages registered tools and exports provider-agnostic / OpenAI function schemas."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        """Register or replace a tool by its unique name."""
        if not tool.name or not tool.name.strip():
            raise ValueError("Tool name must be non-empty")
        self._tools[tool.name] = tool

    def unregister(self, name: str) -> Tool | None:
        """Remove a tool by name if present."""
        return self._tools.pop(name, None)

    async def register_provider(self, provider: ToolProvider) -> list[Tool]:
        """Discover and register all tools exposed by a `ToolProvider` (e.g. MCP)."""
        tools = await provider.list_tools()
        for tool in tools:
            self.register(tool)
        return tools

    def get(self, name: str) -> Tool | None:
        """Look up a registered tool by name."""
        return self._tools.get(name)

    def list_tools(self) -> list[Tool]:
        """Return all registered tool instances in registration order."""
        return list(self._tools.values())

    def list_names(self) -> list[str]:
        """Return all registered tool names in registration order."""
        return list(self._tools.keys())

    def list_specs(self) -> list[ToolSpec]:
        """Return `ToolSpec` descriptors for all registered tools."""
        return [tool.spec for tool in self._tools.values()]

    def openai_tools_schema(self) -> list[dict[str, Any]]:
        """Export registered tools in OpenAI function-calling format."""
        return [
            {
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.input_schema,
                },
            }
            for spec in self.list_specs()
        ]

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    def __len__(self) -> int:
        return len(self._tools)
