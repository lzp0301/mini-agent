"""Typer + Rich 命令行入口：支持单次执行（run）、HTTP 服务（serve）与评测台（eval）。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import typer
from rich.console import Console, Group
from rich.markup import escape
from rich.panel import Panel
from rich.rule import Rule
from rich.text import Text

from mini_agent.app import AgentRuntime, abuild_runtime, build_runtime
from mini_agent.core.models import RunEvent, TaskRun, TaskStatus

_orig_build_runtime = build_runtime

app = typer.Typer(
    name="mini-agent",
    help="轻量、安全、可观测、可评测的极简通用 AI Agent",
    no_args_is_help=True,
)
console = Console()


def _format_payload_preview(payload: dict[str, Any], limit: int = 240) -> str:
    if not payload:
        return ""
    try:
        text = json.dumps(payload, ensure_ascii=False)
    except TypeError:
        text = str(payload)
    if len(text) > limit:
        return text[:limit] + "..."
    return text


class _CLIEventPrinter:
    """有状态的终端事件打印器：支持 `llm_delta` 逐字打字机输出并与 `llm_turn` 衔接去重。"""

    def __init__(self, target_console: Console | None = None) -> None:
        self._console = target_console or console
        self._streaming_step: int | None = None
        self._streamed_steps: set[int] = set()

    def _finish_stream_line(self) -> None:
        if self._streaming_step is not None:
            self._console.print()
            self._streaming_step = None

    def __call__(self, event: RunEvent) -> None:
        etype = event.event_type
        step_tag = f"[dim]step {event.step}[/dim]"
        payload = event.payload or {}

        if etype == "llm_reasoning_delta":
            return

        if etype == "llm_delta":
            delta = payload.get("delta")
            if not isinstance(delta, str) or not delta:
                return
            if self._streaming_step != event.step:
                self._finish_stream_line()
                self._console.print(f"{step_tag} [blue]🤖 模型输出[/blue] ", end="")
                self._streaming_step = event.step
                self._streamed_steps.add(event.step)
            self._console.print(delta, end="", highlight=False, markup=False)
            return

        # 收到任意非 delta 事件前先安全换行，防止终端同行粘连
        self._finish_stream_line()

        if etype in ("tool_call", "tool_start", "before_tool"):
            name = escape(str(payload.get("tool_name") or payload.get("name") or payload.get("tool") or ""))
            decision = payload.get("sandbox_decision")
            if decision == "deny":
                reason = escape(str(payload.get("reason", "policy violation")))
                self._console.print(f"{step_tag} [bold red]🛡 沙箱拦截[/bold red] [bold]{name}[/bold] {reason}")
            else:
                args = payload.get("arguments") or payload.get("args") or {}
                self._console.print(
                    f"{step_tag} [cyan]▶ 调用工具[/cyan] [bold]{name}[/bold] {escape(_format_payload_preview(args, 180))}"
                )
        elif etype in ("tool_result", "after_tool"):
            name = escape(str(payload.get("tool_name") or payload.get("name") or payload.get("tool") or ""))
            is_err = bool(payload.get("is_error"))
            color = "red" if is_err else "green"
            label = "✗ 工具报错" if is_err else "✓ 工具返回"
            preview = escape(str(payload.get("content_preview", payload.get("content", "")))[:200])
            latency = payload.get("latency_ms")
            latency_tag = f" [dim]({latency}ms)[/dim]" if latency is not None else ""
            self._console.print(f"{step_tag} [{color}]{label}[/{color}] [bold]{name}[/bold]{latency_tag} {preview}")
        elif etype in ("sandbox_deny", "tool_denied"):
            reason = escape(str(payload.get("reason", _format_payload_preview(payload))))
            self._console.print(f"{step_tag} [bold red]🛡 沙箱拦截[/bold red] {reason}")
        elif etype in ("guardrail", "doom_loop", "doom_loop_warning", "doom_loop_abort", "budget_exceeded"):
            self._console.print(
                f"{step_tag} [yellow]⚠ 护栏触发 ({escape(etype)})[/yellow] {escape(_format_payload_preview(payload))}"
            )
        elif etype in ("llm_turn", "llm_response", "after_llm"):
            content = escape(str(payload.get("content_preview", payload.get("content", "")))[:200])
            tool_calls = payload.get("tool_calls", [])
            latency = payload.get("latency_ms")
            latency_tag = f" [dim]({latency}ms)[/dim]" if latency is not None else ""
            already_streamed = event.step in self._streamed_steps
            if tool_calls:
                names = escape(
                    ", ".join(
                        tc.get("name", str(tc)) if isinstance(tc, dict) else str(tc)
                        for tc in tool_calls
                    )
                )
                self._console.print(f"{step_tag} [blue]🤖 模型决策[/blue]{latency_tag} 计划调用: {names}")
            elif already_streamed:
                if latency is not None:
                    self._console.print(f"{step_tag} [dim]↳ 本步流式生成完成 ({latency}ms)[/dim]")
            elif content:
                self._console.print(f"{step_tag} [blue]🤖 模型回复[/blue]{latency_tag} {content}")
        elif etype in ("run_canceled", "task_canceled"):
            self._console.print(f"{step_tag} [yellow]⏹ 任务已取消[/yellow] {escape(str(payload.get('reason', '')))}")
        elif etype in ("error", "task_error"):
            self._console.print(f"{step_tag} [bold red]✗ 错误[/bold red] {escape(_format_payload_preview(payload))}")
        else:
            detail = escape(_format_payload_preview(payload, 180))
            suffix = f" {detail}" if detail else ""
            self._console.print(f"{step_tag} [magenta]• {escape(etype)}[/magenta]{suffix}")


_default_printer = _CLIEventPrinter()


def _print_event(event: RunEvent) -> None:
    """用 Rich 友好渲染每一步的 RunEvent（兼容流式 llm_delta 与步骤事件）。"""
    _default_printer(event)


@app.command()
def run(
    prompt: str = typer.Argument(..., help="要执行的任务提示词"),
    config: str = typer.Option("config.yaml", "--config", "-c", help="配置文件路径"),
    provider: str | None = typer.Option(None, "--provider", "-p", help="覆盖默认模型 Provider"),
    system_append: str | None = typer.Option(None, "--system-append", help="追加的系统提示词"),
    record: str | None = typer.Option(None, "--record", help="将交互过程录制到 JSON 磁带路径"),
    replay: str | None = typer.Option(None, "--replay", help="从离线 JSON 磁带回放（不联网）"),
) -> None:
    """运行单个 Agent 任务并流式打印执行过程。"""
    printer = _CLIEventPrinter(console)

    async def _run_once() -> tuple[AgentRuntime, TaskRun]:
        if build_runtime is _orig_build_runtime:
            runtime = await abuild_runtime(
                config_path=config,
                provider_override=provider,
                record_path=record,
                replay_path=replay,
            )
        else:
            runtime = build_runtime(
                config_path=config,
                provider_override=provider,
                record_path=record,
                replay_path=replay,
            )
            if hasattr(runtime, "aconnect_mcp"):
                await runtime.aconnect_mcp()

        try:
            mode = f"replay:{replay}" if replay else runtime.provider_name
            console.print(
                Panel.fit(
                    f"[bold]Provider:[/bold] {mode}\n[bold]Task:[/bold] {prompt}",
                    title="mini-agent run",
                    border_style="cyan",
                )
            )
            task_run = await runtime.runner.run(
                user_prompt=prompt,
                system_append=system_append,
                event_sink=printer,
            )
            return runtime, task_run
        finally:
            printer._finish_stream_line()
            if hasattr(runtime, "aclose"):
                await runtime.aclose()

    runtime, task_run = asyncio.run(_run_once())

    status_style = "green" if task_run.status == TaskStatus.completed else "red"
    output_body = task_run.final_output or task_run.error or "(无输出)"
    trace_path = Path(runtime.config.audit.runs_dir) / task_run.task_id / "trace.jsonl"

    meta_lines = [f"[dim]trace_id:[/dim] {escape(task_run.task_id)}"]
    if task_run.usage.estimated_cost_usd > 0:
        meta_lines.append(f"[dim]估算费用:[/dim] ${task_run.usage.estimated_cost_usd:.6f}")
    artifacts_display = ", ".join(escape(a) for a in task_run.artifacts) if task_run.artifacts else "(无)"
    meta_lines.append(f"[dim]产物文件:[/dim] {artifacts_display}")
    meta_lines.append(f"[dim]回放轨迹:[/dim] {escape(str(trace_path))}")

    title_parts = [
        f"结果 \\[{escape(task_run.status.value)}]",
        f"steps={task_run.steps}",
        f"tokens={task_run.usage.total_tokens}",
    ]
    if task_run.usage.estimated_cost_usd > 0:
        title_parts.append(f"cost=${task_run.usage.estimated_cost_usd:.6f}")

    panel_content = Group(
        Text(output_body),
        Rule(style="dim"),
        Text.from_markup("\n".join(meta_lines)),
    )
    console.print(
        Panel(
            panel_content,
            title=" · ".join(title_parts),
            border_style=status_style,
        )
    )

    if task_run.status == TaskStatus.failed:
        raise typer.Exit(code=1)


@app.command()
def serve(
    config: str = typer.Option("config.yaml", "--config", "-c", help="配置文件路径"),
    host: str = typer.Option("0.0.0.0", "--host", help="监听主机地址"),
    port: int = typer.Option(8000, "--port", help="监听端口"),
) -> None:
    """启动 FastAPI + Uvicorn HTTP 服务（含 SSE 流式推送）。"""
    import uvicorn

    from mini_agent.entry.api import create_app

    fastapi_app = create_app(config_path=config)
    console.print(f"[green]mini-agent API 启动中:[/green] http://{host}:{port}")
    uvicorn.run(fastapi_app, host=host, port=port)


@app.command("eval")
def eval_cmd(
    suite: str = typer.Option("all", "--suite", "-s", help="评测集：all|golden|redteam|fault_tolerance"),
    providers: str | None = typer.Option(None, "--providers", help="逗号分隔的 Provider 列表"),
    offline: bool = typer.Option(False, "--offline", help="离线磁带确定性评测（0 成本）"),
    config: str = typer.Option("config.yaml", "--config", "-c", help="配置文件路径"),
    output_dir: str | None = typer.Option(None, "--output-dir", "-o", help="报告输出目录"),
) -> None:
    """运行 Eval Harness 评测台（延迟导入 evals.runner 避免循环依赖）。"""
    from evals.runner import run_eval_cli

    provider_list = [p.strip() for p in providers.split(",") if p.strip()] if providers else None
    result = run_eval_cli(
        suite=suite,
        providers=provider_list,
        offline=offline,
        config_path=config,
        output_dir=output_dir,
    )
    if isinstance(result, int) and result != 0:
        raise typer.Exit(code=result)
    if hasattr(result, "passed_cases") and hasattr(result, "total_cases"):
        if result.passed_cases < result.total_cases:
            raise typer.Exit(code=1)
    elif hasattr(result, "all_passed") and not result.all_passed:
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
