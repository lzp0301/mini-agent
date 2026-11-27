"""内存态任务管理器：管理任务生命周期（对齐 A2A）、事件流订阅与取消信号。"""

from __future__ import annotations

import asyncio
import inspect
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from mini_agent.core.models import RunEvent, TaskRun, TaskStatus

if TYPE_CHECKING:
    from mini_agent.app import AgentRuntime
    from mini_agent.harness.runner import HarnessRunner


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


TERMINAL_STATUSES = frozenset({
    TaskStatus.completed,
    TaskStatus.failed,
    TaskStatus.canceled,
})


@dataclass
class _TaskEntry:
    run: TaskRun
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    events: list[RunEvent] = field(default_factory=list)
    subscribers: list[asyncio.Queue[RunEvent | None]] = field(default_factory=list)
    bg_task: asyncio.Task[None] | None = None


class TaskManager:
    """内存态 TaskManager，支持异步任务提交、状态查询、SSE 事件订阅与安全取消。

    状态流转严格对齐 A2A：``submitted -> working -> completed / failed / canceled``。
    """

    def __init__(self, runtime: AgentRuntime) -> None:
        self._runtime = runtime
        self._entries: dict[str, _TaskEntry] = {}

    async def submit(
        self,
        prompt: str,
        provider: str | None = None,
        system_append: str | None = None,
        *,
        wait: bool = False,
    ) -> TaskRun:
        """提交一个新任务。

        - ``wait=False``（默认）：后台异步启动，立即返回当前 ``TaskRun``（submitted）。
        - ``wait=True``：等待任务执行完毕并返回最终 ``TaskRun``。
        """
        runner = self._runtime.create_runner_for_provider(provider)
        target_provider = provider or self._runtime.provider_name
        task_id = f"task_{uuid.uuid4().hex[:12]}"
        now = _utc_now_iso()

        task_run = TaskRun(
            task_id=task_id,
            prompt=prompt,
            provider_name=target_provider,
            status=TaskStatus.submitted,
            created_at=now,
            updated_at=now,
        )
        entry = _TaskEntry(run=task_run)
        self._entries[task_id] = entry

        entry.bg_task = asyncio.create_task(
            self._execute(entry, runner, prompt, system_append),
            name=f"mini-agent-{task_id}",
        )

        if wait:
            await entry.done_event.wait()

        return entry.run

    def get(self, task_id: str) -> TaskRun | None:
        """按 ``task_id`` 查询任务快照，不存在返回 ``None``。"""
        entry = self._entries.get(task_id)
        return entry.run if entry is not None else None

    def list_tasks(self) -> list[TaskRun]:
        """返回所有任务列表（按创建顺序）。"""
        return [entry.run for entry in self._entries.values()]

    def cancel(self, task_id: str) -> TaskRun | None:
        """触发取消指定任务。任务不存在返回 ``None``；已终态任务保持原状态返回。"""
        entry = self._entries.get(task_id)
        if entry is None:
            return None

        if entry.run.status in TERMINAL_STATUSES:
            return entry.run

        entry.cancel_event.set()
        if entry.run.status == TaskStatus.submitted:
            entry.run.status = TaskStatus.canceled
            entry.run.updated_at = _utc_now_iso()
        return entry.run

    async def wait_for(self, task_id: str, timeout: float | None = None) -> TaskRun | None:
        """等待指定任务进入终态（超时返回当前快照），任务不存在返回 ``None``。"""
        entry = self._entries.get(task_id)
        if entry is None:
            return None
        try:
            await asyncio.wait_for(entry.done_event.wait(), timeout=timeout)
        except TimeoutError:
            pass
        return entry.run

    async def subscribe(self, task_id: str) -> AsyncIterator[RunEvent]:
        """订阅任务事件流（先补发已产生的历史事件，再实时推送新事件，任务结束后自动停止）。"""
        entry = self._entries.get(task_id)
        if entry is None:
            raise KeyError(task_id)

        history = list(entry.events)
        queue: asyncio.Queue[RunEvent | None] | None = None
        if not entry.done_event.is_set():
            queue = asyncio.Queue()
            entry.subscribers.append(queue)

        try:
            for past_event in history:
                yield past_event

            if queue is None:
                return

            while True:
                event = await queue.get()
                if event is None:
                    break
                yield event
        finally:
            if queue is not None and queue in entry.subscribers:
                entry.subscribers.remove(queue)

    async def shutdown(self) -> None:
        """优雅关闭所有尚未结束的后台任务。"""
        pending: list[asyncio.Task[None]] = []
        for entry in self._entries.values():
            if not entry.done_event.is_set():
                entry.cancel_event.set()
                if entry.bg_task is not None and not entry.bg_task.done():
                    pending.append(entry.bg_task)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def _publish(self, entry: _TaskEntry, event: RunEvent) -> None:
        # Token 级流式分片只实时推给活跃 SSE 订阅者，不写入历史回补列表防内存膨胀
        if event.event_type not in ("llm_delta", "llm_reasoning_delta"):
            entry.events.append(event)
        for queue in list(entry.subscribers):
            queue.put_nowait(event)

    def _finish(self, entry: _TaskEntry) -> None:
        entry.done_event.set()
        for queue in list(entry.subscribers):
            queue.put_nowait(None)

    async def _execute(
        self,
        entry: _TaskEntry,
        runner: HarnessRunner,
        prompt: str,
        system_append: str | None,
    ) -> None:
        task_id = entry.run.task_id

        def _event_sink(event: RunEvent) -> None:
            self._publish(entry, event)

        try:
            if entry.cancel_event.is_set():
                entry.run.status = TaskStatus.canceled
                entry.run.updated_at = _utc_now_iso()
                self._publish(
                    entry,
                    RunEvent(
                        trace_id=task_id,
                        step=0,
                        event_type="task_canceled",
                        timestamp=_utc_now_iso(),
                        payload={"reason": "canceled_before_start"},
                    ),
                )
                return

            entry.run.status = TaskStatus.working
            entry.run.updated_at = _utc_now_iso()

            result = runner.run(
                user_prompt=prompt,
                task_id=task_id,
                system_append=system_append,
                cancel_event=entry.cancel_event,
                event_sink=_event_sink,
            )
            if inspect.isawaitable(result):
                result = await result

            entry.run = result
            if entry.cancel_event.is_set() and entry.run.status not in TERMINAL_STATUSES:
                entry.run.status = TaskStatus.canceled
                entry.run.updated_at = _utc_now_iso()
        except asyncio.CancelledError:
            entry.run.status = TaskStatus.canceled
            entry.run.error = "Task canceled"
            entry.run.updated_at = _utc_now_iso()
            self._publish(
                entry,
                RunEvent(
                    trace_id=task_id,
                    step=entry.run.steps,
                    event_type="task_canceled",
                    timestamp=_utc_now_iso(),
                    payload={"reason": "cancelled_error"},
                ),
            )
        except Exception as exc:
            entry.run.status = TaskStatus.failed
            entry.run.error = str(exc)
            entry.run.updated_at = _utc_now_iso()
            self._publish(
                entry,
                RunEvent(
                    trace_id=task_id,
                    step=entry.run.steps,
                    event_type="error",
                    timestamp=_utc_now_iso(),
                    payload={"error": str(exc)},
                ),
            )
        finally:
            self._finish(entry)


__all__ = ["TaskManager"]
