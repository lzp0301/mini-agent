"""Central tool registry supporting direct registration and async ToolProviders (MCP-ready)."""

from __future__ import annotations

from typing import Any

from mini_agent.tools.base import Tool, ToolProvider, ToolSpec


class ToolRegistry:
    """Manages registered tools and exports provider-agnostic / OpenAI function schemas."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool, *, overwrite: bool = True) -> None:
        """Register a tool by its unique name, optionally preventing silent overwrites."""
        if not tool.name or not tool.name.strip():
            raise ValueError("Tool name must be non-empty")
        if not overwrite and tool.name in self._tools:
            existing = self._tools[tool.name]
            raise ValueError(
                f"Tool '{tool.name}' is already registered "
                f"(existing source='{existing.source}', new source='{tool.source}')"
            )
        self._tools[tool.name] = tool

    def unregister(self, name: str) -> Tool | None:
        """Remove a tool by name if present."""
        return self._tools.pop(name, None)

    async def register_provider(
        self,
        provider: ToolProvider,
        *,
        overwrite: bool = False,
    ) -> list[Tool]:
        """Discover and register all tools exposed by a `ToolProvider` (e.g. MCP).

        When ``overwrite=False`` (the default), validates all discovered tool names
        atomically before mutating the registry so a colliding provider cannot
        silently hijack built-in or previously registered tools.
        """
        tools = await provider.list_tools()
        seen_names: set[str] = set()
        for tool in tools:
            if not tool.name or not tool.name.strip():
                raise ValueError("Tool name must be non-empty")
            if not overwrite:
                if tool.name in self._tools:
                    existing = self._tools[tool.name]
                    raise ValueError(
                        f"Tool '{tool.name}' from provider '{provider.source_name}' conflicts with "
                        f"already-registered tool (existing source='{existing.source}')"
                    )
                if tool.name in seen_names:
                    raise ValueError(
                        f"Duplicate tool name '{tool.name}' returned by provider '{provider.source_name}'"
                    )
            seen_names.add(tool.name)

        for tool in tools:
            self.register(tool, overwrite=overwrite)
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
