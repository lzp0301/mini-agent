"""Core ReAct HarnessRunner with hooks, context compaction, guardrails, and trace checkpointing."""

from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mini_agent.config import AppConfig
from mini_agent.core.models import (
    LLMResponse,
    Message,
    RunEvent,
    TaskRun,
    TaskStatus,
    ToolCall,
    ToolResult,
    utc_now_iso,
)
from mini_agent.harness.context import ContextManager
from mini_agent.harness.guardrails import BudgetGuard, DoomLoopDetector
from mini_agent.harness.hooks import HookContext, HookPipeline
from mini_agent.harness.prompt import PromptAssembler
from mini_agent.providers.base import LLMProvider, call_generate_stream


class HarnessRunner:
    """Executes the ReAct agent loop with full lifecycle hooks, guardrails, and tracing."""

    def __init__(
        self,
        config: AppConfig,
        provider: LLMProvider,
        tool_registry: Any,
        hooks: HookPipeline | None = None,
        prompt_assembler: PromptAssembler | None = None,
        provider_name: str | None = None,
    ) -> None:
        self.config = config
        self.provider = provider
        self.tool_registry = tool_registry
        self.hooks = hooks if hooks is not None else HookPipeline()
        self.prompt_assembler = (
            prompt_assembler
            if prompt_assembler is not None
            else PromptAssembler(config.prompts)
        )
        self.provider_name = provider_name or getattr(
            provider, "name", config.default_provider
        )

    def _get_tools_schema(self) -> list[dict[str, Any]]:
        if self.tool_registry is None:
            return []
        if hasattr(self.tool_registry, "openai_tools_schema"):
            return list(self.tool_registry.openai_tools_schema())
        return []

    async def _invoke_tool(self, tool: Any, tool_call: ToolCall) -> ToolResult:
        """Duck-typed tool invocation avoiding circular import with mini_agent.tools."""
        if hasattr(tool, "execute"):
            result = await tool.execute(
                tool_call.arguments, tool_call_id=tool_call.id
            )
        elif hasattr(tool, "run"):
            maybe_coro = tool.run(tool_call.arguments)
            result = await maybe_coro if inspect.isawaitable(maybe_coro) else maybe_coro
        elif callable(tool):
            maybe_coro = tool(**tool_call.arguments)
            result = await maybe_coro if inspect.isawaitable(maybe_coro) else maybe_coro
        else:
            return ToolResult(
                tool_call_id=tool_call.id,
                name=tool_call.name,
                content=f"Tool '{tool_call.name}' is not executable.",
                is_error=True,
            )

        if isinstance(result, ToolResult):
            if not result.tool_call_id:
                result = result.model_copy(update={"tool_call_id": tool_call.id})
            if not result.name:
                result = result.model_copy(update={"name": tool_call.name})
            return result

        return ToolResult(
            tool_call_id=tool_call.id,
            name=tool_call.name,
            content=str(result),
            is_error=False,
        )

    async def _await_with_cancel(
        self,
        coro: Any,
        cancel_event: asyncio.Event | None,
    ) -> tuple[bool, Any]:
        """Await a coroutine while honoring an optional asyncio.Event cancellation signal."""
        if cancel_event is None:
            return False, await coro
        if cancel_event.is_set():
            coro.close()
            return True, None

        work_task = asyncio.create_task(coro)
        cancel_task = asyncio.create_task(cancel_event.wait())
        try:
            done, _ = await asyncio.wait(
                {work_task, cancel_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_task in done and not work_task.done():
                work_task.cancel()
                try:
                    await work_task
                except asyncio.CancelledError:
                    pass
                return True, None
            return False, work_task.result()
        finally:
            if not cancel_task.done():
                cancel_task.cancel()
                try:
                    await cancel_task
                except asyncio.CancelledError:
                    pass

    async def _emit(
        self,
        trace_file: Path,
        event_sink: Callable[[RunEvent], Any] | None,
        *,
        trace_id: str,
        step: int,
        event_type: str,
        payload: dict[str, Any] | None = None,
        persist: bool = True,
    ) -> RunEvent:
        event = RunEvent(
            trace_id=trace_id,
            step=step,
            event_type=event_type,
            payload=payload or {},
        )
        if persist:
            trace_file.parent.mkdir(parents=True, exist_ok=True)
            with trace_file.open("a", encoding="utf-8") as fh:
                fh.write(event.model_dump_json() + "\n")
                fh.flush()

        if event_sink is not None:
            maybe_coro = event_sink(event)
            if inspect.isawaitable(maybe_coro):
                await maybe_coro
        return event

    async def run(
        self,
        user_prompt: str,
        task_id: str | None = None,
        system_append: str | None = None,
        cancel_event: asyncio.Event | None = None,
        event_sink: Callable[[RunEvent], Any] | None = None,
    ) -> TaskRun:
        run_start_mono = time.monotonic()
        trace_id = task_id or uuid.uuid4().hex[:12]
        task_run = TaskRun(
            task_id=trace_id,
            prompt=user_prompt,
            provider_name=self.provider_name,
            status=TaskStatus.working,
        )
        trace_file = Path(self.config.audit.runs_dir) / trace_id / "trace.jsonl"

        tools_schema = self._get_tools_schema()
        system_prompt = self.prompt_assembler.assemble(
            workspace_dir=self.config.sandbox.workspace_dir,
            provider_name=self.provider_name,
            tools=tools_schema,
            system_append=system_append,
        )
        messages: list[Message] = [
            Message(role="system", content=system_prompt),
            Message(role="user", content=user_prompt),
        ]

        budget_guard = BudgetGuard(self.config.budget)
        doom_detector = DoomLoopDetector(
            threshold=self.config.budget.doom_loop_threshold
        )
        context_mgr = ContextManager(
            self.config.context,
            workspace_dir=self.config.sandbox.workspace_dir,
        )

        run_ctx = HookContext(
            trace_id=trace_id,
            step=0,
            provider_name=self.provider_name,
            messages=messages,
            usage=task_run.usage,
            metadata={"prompt": user_prompt},
        )
        await self.hooks.run_before_run(run_ctx)
        await self._emit(
            trace_file,
            event_sink,
            trace_id=trace_id,
            step=0,
            event_type="run_start",
            payload={
                "prompt": user_prompt,
                "provider_name": self.provider_name,
                "system_prompt": system_prompt,
                "tools": [
                    t.get("function", {}).get("name", "")
                    for t in tools_schema
                    if isinstance(t, dict)
                ],
            },
        )

        step = 0
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    task_run.status = TaskStatus.canceled
                    task_run.error = "Task canceled"
                    await self._emit(
                        trace_file,
                        event_sink,
                        trace_id=trace_id,
                        step=step,
                        event_type="run_canceled",
                        payload={"reason": task_run.error},
                    )
                    break

                next_step = step + 1
                pre_budget = budget_guard.check(
                    steps=next_step, usage=task_run.usage
                )
                if not pre_budget.ok:
                    task_run.status = TaskStatus.failed
                    task_run.error = pre_budget.reason
                    err_ctx = HookContext(
                        trace_id=trace_id,
                        step=step,
                        provider_name=self.provider_name,
                        messages=messages,
                        error=pre_budget.reason,
                        usage=task_run.usage,
                        metadata={"dimension": pre_budget.dimension},
                    )
                    await self.hooks.run_on_error(err_ctx)
                    await self._emit(
                        trace_file,
                        event_sink,
                        trace_id=trace_id,
                        step=step,
                        event_type="budget_exceeded",
                        payload={
                            "dimension": pre_budget.dimension,
                            "reason": pre_budget.reason,
                        },
                    )
                    break

                step = next_step

                # Context compaction before LLM call
                messages, compacted = context_mgr.compact_messages(messages)
                if compacted:
                    await self._emit(
                        trace_file,
                        event_sink,
                        trace_id=trace_id,
                        step=step,
                        event_type="context_compacted",
                        payload={"message_count": len(messages)},
                    )

                llm_ctx = HookContext(
                    trace_id=trace_id,
                    step=step,
                    provider_name=self.provider_name,
                    messages=messages,
                    usage=task_run.usage,
                )
                await self.hooks.run_before_llm(llm_ctx)

                async def _on_delta(text: str) -> None:
                    if not text:
                        return
                    await self._emit(
                        trace_file,
                        event_sink,
                        trace_id=trace_id,
                        step=step,
                        event_type="llm_delta",
                        payload={"delta": text},
                        persist=False,
                    )

                async def _on_reasoning_delta(text: str) -> None:
                    if not text:
                        return
                    await self._emit(
                        trace_file,
                        event_sink,
                        trace_id=trace_id,
                        step=step,
                        event_type="llm_reasoning_delta",
                        payload={"delta": text},
                        persist=False,
                    )

                llm_start_mono = time.monotonic()
                try:
                    canceled, llm_response = await self._await_with_cancel(
                        call_generate_stream(
                            self.provider,
                            messages=messages,
                            tools=tools_schema or None,
                            on_delta=_on_delta,
                            on_reasoning_delta=_on_reasoning_delta,
                        ),
                        cancel_event,
                    )
                except Exception as exc:
                    task_run.status = TaskStatus.failed
                    task_run.error = f"LLM provider error: {exc}"
                    err_ctx = HookContext(
                        trace_id=trace_id,
                        step=step,
                        provider_name=self.provider_name,
                        messages=messages,
                        error=str(exc),
                        usage=task_run.usage,
                        metadata={"error_type": type(exc).__name__},
                    )
                    await self.hooks.run_on_error(err_ctx)
                    await self._emit(
                        trace_file,
                        event_sink,
                        trace_id=trace_id,
                        step=step,
                        event_type="error",
                        payload={"error": task_run.error},
                    )
                    break

                llm_latency_ms = int(round((time.monotonic() - llm_start_mono) * 1000))

                if canceled:
                    task_run.status = TaskStatus.canceled
                    task_run.error = "Task canceled"
                    await self._emit(
                        trace_file,
                        event_sink,
                        trace_id=trace_id,
                        step=step,
                        event_type="run_canceled",
                        payload={"reason": task_run.error},
                    )
                    break

                assert isinstance(llm_response, LLMResponse)
                task_run.steps = step
                task_run.usage.add(llm_response.usage)
                task_run.updated_at = utc_now_iso()

                llm_ctx.llm_response = llm_response
                llm_ctx.usage = task_run.usage
                llm_ctx.metadata["latency_ms"] = llm_latency_ms
                await self.hooks.run_after_llm(llm_ctx)

                await self._emit(
                    trace_file,
                    event_sink,
                    trace_id=trace_id,
                    step=step,
                    event_type="llm_turn",
                    payload={
                        "content_preview": llm_response.content[:500],
                        "reasoning_preview": llm_response.reasoning[:4000],
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "name": tc.name,
                                "arguments": tc.arguments,
                            }
                            for tc in llm_response.tool_calls
                        ],
                        "finish_reason": llm_response.finish_reason,
                        "raw_model": llm_response.raw_model,
                        "usage": llm_response.usage.model_dump(),
                        "latency_ms": llm_latency_ms,
                    },
                )

                messages.append(
                    Message(
                        role="assistant",
                        content=llm_response.content,
                        tool_calls=llm_response.tool_calls,
                    )
                )

                # Post-LLM budget check (catches token / cost / wall-time overruns immediately)
                post_budget = budget_guard.check(
                    steps=step, usage=task_run.usage
                )
                if not post_budget.ok:
                    task_run.status = TaskStatus.failed
                    task_run.error = post_budget.reason
                    err_ctx = HookContext(
                        trace_id=trace_id,
                        step=step,
                        provider_name=self.provider_name,
                        messages=messages,
                        llm_response=llm_response,
                        error=post_budget.reason,
                        usage=task_run.usage,
                        metadata={"dimension": post_budget.dimension},
                    )
                    await self.hooks.run_on_error(err_ctx)
                    await self._emit(
                        trace_file,
                        event_sink,
                        trace_id=trace_id,
                        step=step,
                        event_type="budget_exceeded",
                        payload={
                            "dimension": post_budget.dimension,
                            "reason": post_budget.reason,
                        },
                    )
                    break

                # No tool calls => final answer reached
                if not llm_response.tool_calls:
                    task_run.final_output = llm_response.content
                    task_run.status = TaskStatus.completed
                    break

                # Execute requested tool calls
                abort_loop = False
                for tool_call in llm_response.tool_calls:
                    if cancel_event is not None and cancel_event.is_set():
                        task_run.status = TaskStatus.canceled
                        task_run.error = "Task canceled"
                        await self._emit(
                            trace_file,
                            event_sink,
                            trace_id=trace_id,
                            step=step,
                            event_type="run_canceled",
                            payload={"reason": task_run.error},
                        )
                        abort_loop = True
                        break

                    tool_ctx = HookContext(
                        trace_id=trace_id,
                        step=step,
                        provider_name=self.provider_name,
                        messages=messages,
                        tool_call=tool_call,
                        usage=task_run.usage,
                    )
                    decision = await self.hooks.run_before_tool(tool_ctx)

                    await self._emit(
                        trace_file,
                        event_sink,
                        trace_id=trace_id,
                        step=step,
                        event_type="tool_call",
                        payload={
                            "tool_call_id": tool_call.id,
                            "tool_name": tool_call.name,
                            "arguments": tool_call.arguments,
                            "sandbox_decision": decision.action,
                            "reason": decision.reason,
                        },
                    )

                    tool_start_mono = time.monotonic()
                    if decision.action == "deny":
                        tool_result = ToolResult(
                            tool_call_id=tool_call.id,
                            name=tool_call.name,
                            content=(
                                f"Sandbox denied tool '{tool_call.name}': "
                                f"{decision.reason or 'policy violation'}"
                            ),
                            is_error=True,
                            metadata={
                                "denied": True,
                                "reason": decision.reason,
                            },
                        )
                    else:
                        tool = (
                            self.tool_registry.get(tool_call.name)
                            if self.tool_registry is not None
                            else None
                        )
                        if tool is None:
                            tool_result = ToolResult(
                                tool_call_id=tool_call.id,
                                name=tool_call.name,
                                content=f"Unknown tool: '{tool_call.name}'",
                                is_error=True,
                                metadata={"error_type": "unknown_tool"},
                            )
                        else:
                            try:
                                tool_result = await self._invoke_tool(
                                    tool, tool_call
                                )
                            except Exception as exc:
                                err_ctx = HookContext(
                                    trace_id=trace_id,
                                    step=step,
                                    provider_name=self.provider_name,
                                    messages=messages,
                                    tool_call=tool_call,
                                    error=str(exc),
                                    usage=task_run.usage,
                                    metadata={"error_type": type(exc).__name__},
                                )
                                await self.hooks.run_on_error(err_ctx)
                                tool_result = ToolResult(
                                    tool_call_id=tool_call.id,
                                    name=tool_call.name,
                                    content=(
                                        f"Tool '{tool_call.name}' failed: {exc}"
                                    ),
                                    is_error=True,
                                    metadata={
                                        "error_type": type(exc).__name__,
                                    },
                                )

                    tool_latency_ms = int(
                        round((time.monotonic() - tool_start_mono) * 1000)
                    )

                    # Track files written by write_file as run artifacts (deduplicated)
                    if (
                        not tool_result.is_error
                        and tool_call.name == "write_file"
                        and tool_result.metadata.get("path")
                    ):
                        written_path = str(tool_result.metadata["path"])
                        if written_path not in task_run.artifacts:
                            task_run.artifacts.append(written_path)

                    # Offload oversized tool output to workspace/.artifacts/
                    display_content, artifact_rel_path = (
                        context_mgr.offload_tool_output(
                            step=step,
                            tool_name=tool_call.name,
                            content=tool_result.content,
                        )
                    )
                    if artifact_rel_path is not None:
                        if artifact_rel_path not in task_run.artifacts:
                            task_run.artifacts.append(artifact_rel_path)
                        tool_result = tool_result.model_copy(
                            update={
                                "content": display_content,
                                "metadata": {
                                    **tool_result.metadata,
                                    "offloaded": True,
                                    "artifact_path": artifact_rel_path,
                                },
                            }
                        )

                    tool_ctx.tool_result = tool_result
                    tool_ctx.metadata["latency_ms"] = tool_latency_ms
                    await self.hooks.run_after_tool(tool_ctx)

                    await self._emit(
                        trace_file,
                        event_sink,
                        trace_id=trace_id,
                        step=step,
                        event_type="tool_result",
                        payload={
                            "tool_call_id": tool_result.tool_call_id,
                            "tool_name": tool_result.name,
                            "is_error": tool_result.is_error,
                            "artifact_path": artifact_rel_path,
                            "latency_ms": tool_latency_ms,
                            "metadata": dict(tool_result.metadata),
                            "content_preview": tool_result.content[:2000],
                        },
                    )

                    messages.append(
                        Message(
                            role="tool",
                            content=tool_result.content,
                            tool_call_id=tool_call.id,
                            name=tool_call.name,
                        )
                    )

                    # Doom-loop detection & corrective nudge or circuit breaker
                    doom = doom_detector.record(tool_call, tool_result)
                    if doom.triggered:
                        if doom.action == "warn":
                            messages.append(
                                Message(
                                    role="user",
                                    content=doom.injection_message,
                                )
                            )
                            await self._emit(
                                trace_file,
                                event_sink,
                                trace_id=trace_id,
                                step=step,
                                event_type="doom_loop_warning",
                                payload={"reason": doom.reason},
                            )
                        elif doom.action == "abort":
                            task_run.status = TaskStatus.failed
                            task_run.error = doom.reason
                            err_ctx = HookContext(
                                trace_id=trace_id,
                                step=step,
                                provider_name=self.provider_name,
                                messages=messages,
                                tool_call=tool_call,
                                tool_result=tool_result,
                                error=doom.reason,
                                usage=task_run.usage,
                            )
                            await self.hooks.run_on_error(err_ctx)
                            await self._emit(
                                trace_file,
                                event_sink,
                                trace_id=trace_id,
                                step=step,
                                event_type="doom_loop_abort",
                                payload={"reason": doom.reason},
                            )
                            abort_loop = True
                            break

                if abort_loop:
                    break

        except asyncio.CancelledError:
            task_run.status = TaskStatus.canceled
            task_run.error = "Task canceled"
            await self._emit(
                trace_file,
                event_sink,
                trace_id=trace_id,
                step=step,
                event_type="run_canceled",
                payload={"reason": task_run.error},
            )
        finally:
            duration_ms = int(round((time.monotonic() - run_start_mono) * 1000))
            task_run.updated_at = utc_now_iso()
            end_ctx = HookContext(
                trace_id=trace_id,
                step=task_run.steps,
                provider_name=self.provider_name,
                messages=messages,
                error=task_run.error,
                usage=task_run.usage,
                metadata={
                    "status": task_run.status.value,
                    "final_output": task_run.final_output,
                    "artifacts": list(task_run.artifacts),
                    "duration_ms": duration_ms,
                },
            )
            await self.hooks.run_after_run(end_ctx)
            await self._emit(
                trace_file,
                event_sink,
                trace_id=trace_id,
                step=task_run.steps,
                event_type="run_end",
                payload={
                    "status": task_run.status.value,
                    "final_output": task_run.final_output[:500],
                    "error": task_run.error,
                    "steps": task_run.steps,
                    "usage": task_run.usage.model_dump(),
                    "artifacts": list(task_run.artifacts),
                    "duration_ms": duration_ms,
                },
            )

        return task_run


__all__ = ["HarnessRunner"]
