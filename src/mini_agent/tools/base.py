"""Unified Tool, ToolSpec, and ToolProvider abstractions (MCP-ready)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from mini_agent.core.models import ToolResult


class ToolSpec(BaseModel):
    """Serializable tool specification derived from a Tool's Pydantic args model."""

    name: str
    description: str
    input_schema: dict[str, Any] = Field(default_factory=dict)
    source: str = "builtin"


class Tool(ABC):
    """Base tool interface using `args_model` as the single source of truth for schema."""

    name: str
    description: str
    args_model: type[BaseModel]
    source: str = "builtin"

    @property
    def input_schema(self) -> dict[str, Any]:
        """Auto-derive JSON Schema from `args_model`."""
        return self.args_model.model_json_schema()

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.name,
            description=self.description,
            input_schema=self.input_schema,
            source=self.source,
        )

    def validate_args(self, arguments: dict[str, Any]) -> BaseModel:
        return self.args_model.model_validate(arguments)

    @abstractmethod
    async def run(self, args: Any) -> ToolResult:
        """Execute the tool using already-validated Pydantic arguments."""

    async def execute(
        self,
        arguments: dict[str, Any] | None = None,
        *,
        tool_call_id: str = "",
        **kwargs: Any,
    ) -> ToolResult:
        """Validate raw arguments and invoke `run`, returning a `ToolResult`."""
        raw_args: dict[str, Any] = {}
        if arguments is not None:
            raw_args.update(arguments)
        if kwargs:
            raw_args.update(kwargs)

        try:
            parsed = self.validate_args(raw_args)
        except ValidationError as exc:
            return ToolResult(
                tool_call_id=tool_call_id,
                name=self.name,
                content=f"Invalid arguments for tool '{self.name}': {exc}",
                is_error=True,
                metadata={"error_type": "validation_error"},
            )

        result = await self.run(parsed)
        if tool_call_id and not result.tool_call_id:
            result = result.model_copy(update={"tool_call_id": tool_call_id})
        if not result.name:
            result = result.model_copy(update={"name": self.name})
        return result


class ToolProvider(ABC):
    """Extension point for dynamic tool discovery (e.g. BuiltinToolProvider, future MCPToolProvider)."""

    source_name: str = "custom"

    @abstractmethod
    async def list_tools(self) -> list[Tool]:
        """Return all tools currently exposed by this provider."""
