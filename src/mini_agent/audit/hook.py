"""Lifecycle audit hook observing all runs, LLM turns, tool calls, and errors."""

from __future__ import annotations

from typing import Any

from mini_agent.audit.logger import AuditLogger
from mini_agent.harness.hooks import HarnessHook, HookContext, HookDecision

_PREVIEW_LIMIT = 500


def _truncate(text: str, limit: int = _PREVIEW_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"... [truncated {len(text) - limit} chars]"


def _extract_sandbox_decision(metadata: dict[str, Any]) -> tuple[str, str]:
    """Normalize `ctx.metadata['sandbox_decision']` from HookDecision, dict, or str."""
    raw = metadata.get("sandbox_decision")
    if raw is None:
        return "allow", ""
    if isinstance(raw, HookDecision):
        return raw.action, raw.reason
    if isinstance(raw, dict):
        action = str(raw.get("action", "allow"))
        reason = str(raw.get("reason", ""))
        return action, reason
    if isinstance(raw, str):
        reason = str(metadata.get("sandbox_reason", ""))
        return raw, reason
    return "allow", ""


class AuditHook(HarnessHook):
    """Low-priority (priority=900) full-lifecycle observer writing to AuditLogger."""

    priority: int = 900

    def __init__(self, logger: AuditLogger) -> None:
        self.logger = logger

    async def before_run(self, ctx: HookContext) -> None:
        self.logger.log(
            event_type="run_start",
            trace_id=ctx.trace_id,
            step=ctx.step,
            payload={
                "provider_name": ctx.provider_name,
                "message_count": len(ctx.messages),
                "metadata": dict(ctx.metadata),
            },
        )

    async def after_llm(self, ctx: HookContext) -> None:
        resp = ctx.llm_response
        payload: dict[str, Any] = {
            "provider_name": ctx.provider_name,
            "usage": ctx.usage.model_dump() if ctx.usage is not None else {},
        }
        if resp is not None:
            payload.update(
                {
                    "raw_model": resp.raw_model,
                    "finish_reason": resp.finish_reason,
                    "content_preview": _truncate(resp.content or ""),
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "name": tc.name,
                            "arguments": tc.arguments,
                        }
                        for tc in resp.tool_calls
                    ],
                    "turn_usage": resp.usage.model_dump() if resp.usage is not None else {},
                }
            )
        if "latency_ms" in ctx.metadata and ctx.metadata["latency_ms"] is not None:
            payload["latency_ms"] = ctx.metadata["latency_ms"]
        self.logger.log(
            event_type="llm_turn",
            trace_id=ctx.trace_id,
            step=ctx.step,
            payload=payload,
        )

    async def before_tool(self, ctx: HookContext) -> HookDecision:
        if ctx.tool_call is None:
            return HookDecision(action="allow")

        decision, reason = _extract_sandbox_decision(ctx.metadata)
        if decision == "deny":
            self.logger.log(
                event_type="tool_call",
                trace_id=ctx.trace_id,
                step=ctx.step,
                payload={
                    "tool_call_id": ctx.tool_call.id,
                    "tool_name": ctx.tool_call.name,
                    "arguments": ctx.tool_call.arguments,
                    "sandbox_decision": "deny",
                    "reason": reason,
                },
            )
            ctx.metadata["_audit_logged_deny_id"] = ctx.tool_call.id

        return HookDecision(action="allow")

    async def after_tool(self, ctx: HookContext) -> None:
        if ctx.tool_call is None:
            return

        decision, reason = _extract_sandbox_decision(ctx.metadata)
        # Avoid duplicate log if already recorded as denied in before_tool
        if decision == "deny" and ctx.metadata.get("_audit_logged_deny_id") == ctx.tool_call.id:
            return

        payload: dict[str, Any] = {
            "tool_call_id": ctx.tool_call.id,
            "tool_name": ctx.tool_call.name,
            "arguments": ctx.tool_call.arguments,
            "sandbox_decision": decision,
            "reason": reason,
        }
        if ctx.tool_result is not None:
            payload["is_error"] = ctx.tool_result.is_error
            payload["result_preview"] = _truncate(ctx.tool_result.content or "")
            payload["result_metadata"] = dict(ctx.tool_result.metadata)
        if "latency_ms" in ctx.metadata and ctx.metadata["latency_ms"] is not None:
            payload["latency_ms"] = ctx.metadata["latency_ms"]

        self.logger.log(
            event_type="tool_call",
            trace_id=ctx.trace_id,
            step=ctx.step,
            payload=payload,
        )

    async def on_error(self, ctx: HookContext) -> None:
        payload: dict[str, Any] = {
            "provider_name": ctx.provider_name,
            "error": str(ctx.error) if ctx.error is not None else "",
            "error_type": (
                type(ctx.error).__name__
                if isinstance(ctx.error, BaseException)
                else ("error" if ctx.error else "UnknownError")
            ),
        }
        if ctx.tool_call is not None:
            payload["tool_name"] = ctx.tool_call.name
            payload["tool_call_id"] = ctx.tool_call.id
        self.logger.log(
            event_type="error",
            trace_id=ctx.trace_id,
            step=ctx.step,
            payload=payload,
        )

    async def after_run(self, ctx: HookContext) -> None:
        payload: dict[str, Any] = {
            "provider_name": ctx.provider_name,
            "steps": ctx.step,
            "usage": ctx.usage.model_dump() if ctx.usage is not None else {},
            "status": ctx.metadata.get("status", "completed"),
        }
        if "final_output" in ctx.metadata and isinstance(ctx.metadata["final_output"], str):
            payload["final_output_preview"] = _truncate(ctx.metadata["final_output"])
        if "duration_ms" in ctx.metadata and ctx.metadata["duration_ms"] is not None:
            payload["duration_ms"] = ctx.metadata["duration_ms"]
        self.logger.log(
            event_type="run_end",
            trace_id=ctx.trace_id,
            step=ctx.step,
            payload=payload,
        )
