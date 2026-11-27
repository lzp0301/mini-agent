"""Unified domain models shared across providers, tools, sandbox, audit, and entrypoints."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


class TaskStatus(str, Enum):
    """A2A-aligned lifecycle states for an agent task."""

    submitted = "submitted"
    working = "working"
    input_required = "input_required"
    completed = "completed"
    failed = "failed"
    canceled = "canceled"


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolResult(BaseModel):
    tool_call_id: str
    name: str
    content: str
    is_error: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)


class Usage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0

    def add(self, other: Usage) -> None:
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.total_tokens += other.total_tokens
        self.estimated_cost_usd = round(
            self.estimated_cost_usd + other.estimated_cost_usd, 8
        )


class Message(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None


class LLMResponse(BaseModel):
    content: str = ""
    reasoning: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    finish_reason: str = "stop"
    raw_model: str = ""


class RunEvent(BaseModel):
    trace_id: str
    step: int
    event_type: str
    timestamp: str = Field(default_factory=utc_now_iso)
    payload: dict[str, Any] = Field(default_factory=dict)


class TaskRun(BaseModel):
    task_id: str
    prompt: str
    provider_name: str
    status: TaskStatus = TaskStatus.submitted
    final_output: str = ""
    error: str | None = None
    steps: int = 0
    usage: Usage = Field(default_factory=Usage)
    artifacts: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


__all__ = [
    "LLMResponse",
    "Message",
    "RunEvent",
    "TaskRun",
    "TaskStatus",
    "ToolCall",
    "ToolResult",
    "Usage",
    "utc_now_iso",
]
