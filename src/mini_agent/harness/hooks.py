"""Lifecycle hook abstractions and priority-ordered HookPipeline."""

from __future__ import annotations

from abc import ABC
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from mini_agent.core.models import LLMResponse, Message, ToolCall, ToolResult, Usage


class HookDecision(BaseModel):
    action: Literal["allow", "deny", "modify"] = "allow"
    reason: str = ""
    modified_data: dict[str, Any] | None = None


class HookContext(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    trace_id: str
    step: int = 0
    provider_name: str = ""
    messages: list[Message] = Field(default_factory=list)
    tool_call: ToolCall | None = None
    tool_result: ToolResult | None = None
    llm_response: LLMResponse | None = None
    error: str | Exception | None = None
    usage: Usage = Field(default_factory=Usage)
    metadata: dict[str, Any] = Field(default_factory=dict)


class HarnessHook(ABC):
    """Base lifecycle hook. Lower priority values execute earlier."""

    priority: int = 100

    async def before_run(self, ctx: HookContext) -> None:
        return None

    async def before_llm(self, ctx: HookContext) -> None:
        return None

    async def after_llm(self, ctx: HookContext) -> None:
        return None

    async def before_tool(self, ctx: HookContext) -> HookDecision:
        return HookDecision(action="allow")

    async def after_tool(self, ctx: HookContext) -> None:
        return None

    async def on_error(self, ctx: HookContext) -> None:
        return None

    async def after_run(self, ctx: HookContext) -> None:
        return None


class HookPipeline:
    """Executes HarnessHook instances sorted by ascending priority."""

    OBSERVER_MIN_PRIORITY: int = 500

    def __init__(self, hooks: Sequence[HarnessHook] | None = None) -> None:
        self._hooks: list[HarnessHook] = sorted(
            list(hooks or []), key=lambda h: h.priority
        )

    @property
    def hooks(self) -> list[HarnessHook]:
        return list(self._hooks)

    def add(self, hook: HarnessHook) -> None:
        self._hooks.append(hook)
        self._hooks.sort(key=lambda h: h.priority)

    async def run_before_run(self, ctx: HookContext) -> None:
        for hook in self._hooks:
            await hook.before_run(ctx)

    async def run_before_llm(self, ctx: HookContext) -> None:
        for hook in self._hooks:
            await hook.before_llm(ctx)

    async def run_after_llm(self, ctx: HookContext) -> None:
        for hook in self._hooks:
            await hook.after_llm(ctx)

    async def run_before_tool(self, ctx: HookContext) -> HookDecision:
        """Run before_tool hooks in ascending priority order.

        If a hook returns `deny`, stop invoking further enforcement hooks
        (priority < OBSERVER_MIN_PRIORITY), store the decision in
        `ctx.metadata["sandbox_decision"]`, and still notify low-priority
        observer hooks (priority >= OBSERVER_MIN_PRIORITY, e.g. AuditHook at 900)
        so blocked attempts are recorded.
        """
        final_decision = HookDecision(action="allow")
        ctx.metadata["sandbox_decision"] = {
            "action": "allow",
            "reason": "",
        }
        denied = False

        for hook in self._hooks:
            if denied:
                if hook.priority >= self.OBSERVER_MIN_PRIORITY:
                    await hook.before_tool(ctx)
                continue

            decision = await hook.before_tool(ctx)
            if decision is None:
                decision = HookDecision(action="allow")

            if decision.action == "deny":
                denied = True
                final_decision = decision
                ctx.metadata["sandbox_decision"] = {
                    "action": "deny",
                    "reason": decision.reason,
                    "hook": hook.__class__.__name__,
                }
            elif decision.action == "modify":
                final_decision = decision
                ctx.metadata["sandbox_decision"] = {
                    "action": "modify",
                    "reason": decision.reason,
                    "hook": hook.__class__.__name__,
                }
                if decision.modified_data is not None and ctx.tool_call is not None:
                    if (
                        "arguments" in decision.modified_data
                        and isinstance(decision.modified_data["arguments"], dict)
                    ):
                        ctx.tool_call.arguments = dict(decision.modified_data["arguments"])
                    else:
                        ctx.tool_call.arguments.update(decision.modified_data)

        return final_decision

    async def run_after_tool(self, ctx: HookContext) -> None:
        for hook in self._hooks:
            await hook.after_tool(ctx)

    async def run_on_error(self, ctx: HookContext) -> None:
        for hook in self._hooks:
            await hook.on_error(ctx)

    async def run_after_run(self, ctx: HookContext) -> None:
        for hook in self._hooks:
            await hook.after_run(ctx)


__all__ = [
    "HarnessHook",
    "HookContext",
    "HookDecision",
    "HookPipeline",
]
