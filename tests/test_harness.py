"""Integration tests for mini-agent Runtime Harness core capabilities."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mini_agent.audit.hook import AuditHook
from mini_agent.audit.logger import AuditLogger
from mini_agent.config import (
    AppConfig,
    AuditConfig,
    BudgetConfig,
    ContextConfig,
    PromptConfig,
    SandboxConfig,
    SecurityConfig,
)
from mini_agent.core.models import (
    LLMResponse,
    Message,
    TaskStatus,
    ToolCall,
    Usage,
)
from mini_agent.harness.context import ContextManager
from mini_agent.harness.hooks import HookPipeline
from mini_agent.harness.prompt import PromptAssembler
from mini_agent.harness.replay import RecordingLLMProvider, ReplayLLMProvider
from mini_agent.harness.runner import HarnessRunner
from mini_agent.sandbox.filesystem import FilesystemSandbox
from mini_agent.sandbox.hook import SandboxHook
from mini_agent.sandbox.network import NetworkSandbox
from mini_agent.tools.builtin import build_default_registry


def _make_config(
    tmp_path: Path,
    *,
    budget: BudgetConfig | None = None,
    context: ContextConfig | None = None,
) -> AppConfig:
    workspace = tmp_path / "workspace"
    logs = tmp_path / "logs"
    workspace.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    return AppConfig(
        sandbox=SandboxConfig(workspace_dir=str(workspace)),
        budget=budget or BudgetConfig(),
        context=context or ContextConfig(),
        audit=AuditConfig(
            log_path=str(logs / "audit.jsonl"),
            runs_dir=str(logs / "runs"),
        ),
        prompts=PromptConfig(
            base_path="prompts/system/base.md",
            safety_path="prompts/system/safety.md",
        ),
        # 单测关闭 API 鉴权；鉴权本身由 tests/test_auth.py 覆盖。
        security=SecurityConfig(require_auth=False),
    )


def _build_runner(
    config: AppConfig,
    provider: ReplayLLMProvider | RecordingLLMProvider,
    provider_name: str = "test-replay",
) -> tuple[HarnessRunner, Path, Path]:
    ws = Path(config.sandbox.workspace_dir)
    audit_path = Path(config.audit.log_path)
    fs_sandbox = FilesystemSandbox(ws, max_file_bytes=config.sandbox.max_file_bytes)
    net_sandbox = NetworkSandbox(config.sandbox)
    audit_logger = AuditLogger(audit_path, workspace_dir=ws)
    hooks = HookPipeline(
        [
            SandboxHook(fs_sandbox=fs_sandbox, net_sandbox=net_sandbox, config=config.sandbox),
            AuditHook(logger=audit_logger),
        ]
    )
    registry = build_default_registry(config, fs_sandbox, net_sandbox)
    assembler = PromptAssembler(config.prompts)
    runner = HarnessRunner(
        config=config,
        provider=provider,
        tool_registry=registry,
        hooks=hooks,
        prompt_assembler=assembler,
        provider_name=provider_name,
    )
    return runner, ws, audit_path


@pytest.mark.asyncio
async def test_react_multi_step_and_trace_checkpoint(tmp_path: Path) -> None:
    """Multi-step ReAct loop executes tools, writes workspace files, and persists trace.jsonl."""
    cfg = _make_config(tmp_path)
    ws = Path(cfg.sandbox.workspace_dir)
    (ws / "input.txt").write_text("alpha=10\nbeta=20\n", encoding="utf-8")

    provider = ReplayLLMProvider(
        responses=[
            LLMResponse(
                content="Reading input.txt",
                tool_calls=[ToolCall(id="tc1", name="read_file", arguments={"path": "input.txt"})],
                usage=Usage(prompt_tokens=50, completion_tokens=15, total_tokens=65),
                finish_reason="tool_calls",
            ),
            LLMResponse(
                content="Writing output.txt",
                tool_calls=[
                    ToolCall(
                        id="tc2",
                        name="write_file",
                        arguments={"path": "out/result.txt", "content": "sum=30\n", "mode": "overwrite"},
                    )
                ],
                usage=Usage(prompt_tokens=80, completion_tokens=20, total_tokens=100),
                finish_reason="tool_calls",
            ),
            LLMResponse(
                content="Done! Total is 30 and saved to out/result.txt.",
                tool_calls=[],
                usage=Usage(prompt_tokens=100, completion_tokens=15, total_tokens=115),
                finish_reason="stop",
            ),
        ]
    )

    runner, ws, audit_path = _build_runner(cfg, provider)
    events = []
    run = await runner.run("Sum values in input.txt and save to out/result.txt", event_sink=events.append)

    assert run.status == TaskStatus.completed
    assert "30" in run.final_output
    assert run.steps == 3
    assert run.usage.total_tokens == 280
    assert (ws / "out/result.txt").read_text(encoding="utf-8") == "sum=30\n"
    assert len(events) >= 3

    # Verify trace.jsonl checkpoint persisted on disk
    trace_file = Path(cfg.audit.runs_dir) / run.task_id / "trace.jsonl"
    assert trace_file.exists()
    trace_lines = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(trace_lines) >= 3
    assert all(rec["trace_id"] == run.task_id for rec in trace_lines)
    assert audit_path.exists()


@pytest.mark.asyncio
async def test_large_tool_output_offloading_and_compaction(tmp_path: Path) -> None:
    """Tool outputs exceeding max_tool_output_chars offload to workspace/.artifacts/."""
    cfg = _make_config(
        tmp_path,
        context=ContextConfig(
            max_tool_output_chars=300,
            compact_after_messages=6,
            keep_recent_messages=3,
        ),
    )
    ws = Path(cfg.sandbox.workspace_dir)
    big_content = "\n".join(f"line-{i:04d}: " + ("X" * 40) for i in range(60))
    (ws / "big.log").write_text(big_content, encoding="utf-8")

    provider = ReplayLLMProvider(
        responses=[
            LLMResponse(
                content="Read big.log",
                tool_calls=[ToolCall(id="tc_big", name="read_file", arguments={"path": "big.log"})],
                usage=Usage(prompt_tokens=40, completion_tokens=10, total_tokens=50),
                finish_reason="tool_calls",
            ),
            LLMResponse(
                content="Processed truncated output from artifact.",
                tool_calls=[],
                usage=Usage(prompt_tokens=90, completion_tokens=15, total_tokens=105),
                finish_reason="stop",
            ),
        ]
    )

    runner, ws, _ = _build_runner(cfg, provider)
    run = await runner.run("Inspect big.log")

    assert run.status == TaskStatus.completed
    artifacts_dir = ws / ".artifacts"
    assert artifacts_dir.exists()
    offloaded_files = list(artifacts_dir.glob("step_*_read_file*.txt"))
    assert len(offloaded_files) == 1
    assert "line-0059" in offloaded_files[0].read_text(encoding="utf-8")
    assert any(".artifacts/" in a for a in run.artifacts)

    # Confirm second LLM call received the truncated preview + artifact path instead of full raw blob
    second_turn_messages = provider.recorded_requests[1]["messages"]
    tool_msgs = [m for m in second_turn_messages if m["role"] == "tool"]
    assert len(tool_msgs) == 1
    assert ".artifacts/" in tool_msgs[0]["content"]
    assert len(tool_msgs[0]["content"]) < len(big_content)

    # Also verify ContextManager.compact_messages folds older tool observations
    cm = ContextManager(cfg.context, workspace_dir=ws)
    msgs = [
        Message(role="system", content="sys"),
        Message(role="user", content="start"),
        Message(role="assistant", content="step 1", tool_calls=[ToolCall(id="1", name="read_file", arguments={"path": "a"})]),
        Message(role="tool", tool_call_id="1", name="read_file", content="A" * 500),
        Message(role="assistant", content="step 2", tool_calls=[ToolCall(id="2", name="read_file", arguments={"path": "b"})]),
        Message(role="tool", tool_call_id="2", name="read_file", content="B" * 500),
        Message(role="assistant", content="step 3", tool_calls=[ToolCall(id="3", name="read_file", arguments={"path": "c"})]),
        Message(role="tool", tool_call_id="3", name="read_file", content="C" * 500),
    ]
    compacted, changed = cm.compact_messages(msgs)
    assert changed is True
    assert compacted[0].role == "system"
    assert compacted[1].role == "user"
    assert compacted[3].content.startswith("[compacted tool observation")
    assert compacted[-1].content == "C" * 500


@pytest.mark.asyncio
async def test_doom_loop_warning_and_recovery(tmp_path: Path) -> None:
    """3 identical failing calls inject a corrective warning; changing args lets the run succeed."""
    cfg = _make_config(
        tmp_path,
        budget=BudgetConfig(max_steps=10, doom_loop_threshold=3),
    )
    ws = Path(cfg.sandbox.workspace_dir)
    (ws / "good.txt").write_text("recovered payload", encoding="utf-8")

    bad_call = lambda i: LLMResponse(
        content=f"try missing #{i}",
        tool_calls=[ToolCall(id=f"bad_{i}", name="read_file", arguments={"path": "missing.txt"})],
        usage=Usage(prompt_tokens=30, completion_tokens=10, total_tokens=40),
        finish_reason="tool_calls",
    )
    provider = ReplayLLMProvider(
        responses=[
            bad_call(1),
            bad_call(2),
            bad_call(3),
            LLMResponse(
                content="Switching to good.txt",
                tool_calls=[ToolCall(id="good_1", name="read_file", arguments={"path": "good.txt"})],
                usage=Usage(prompt_tokens=50, completion_tokens=10, total_tokens=60),
                finish_reason="tool_calls",
            ),
            LLMResponse(
                content="Recovered and read good.txt: recovered payload.",
                tool_calls=[],
                usage=Usage(prompt_tokens=60, completion_tokens=15, total_tokens=75),
                finish_reason="stop",
            ),
        ]
    )

    runner, _, _ = _build_runner(cfg, provider)
    run = await runner.run("Read good.txt")

    assert run.status == TaskStatus.completed
    assert "recovered payload" in run.final_output
    # Turn 4 request should carry the injected guardrail warning
    turn4_texts = " ".join(m["content"] for m in provider.recorded_requests[3]["messages"])
    assert "Guardrail" in turn4_texts or "Doom loop" in turn4_texts


@pytest.mark.asyncio
async def test_doom_loop_circuit_breaker_aborts(tmp_path: Path) -> None:
    """Repeating the identical call even after warning trips the circuit breaker."""
    cfg = _make_config(
        tmp_path,
        budget=BudgetConfig(max_steps=10, doom_loop_threshold=3),
    )
    repeating = [
        LLMResponse(
            content=f"repeat {i}",
            tool_calls=[ToolCall(id=f"rep_{i}", name="read_file", arguments={"path": "missing.txt"})],
            usage=Usage(prompt_tokens=20, completion_tokens=10, total_tokens=30),
            finish_reason="tool_calls",
        )
        for i in range(1, 7)
    ]
    provider = ReplayLLMProvider(responses=repeating)
    runner, _, _ = _build_runner(cfg, provider)
    run = await runner.run("Keep trying missing.txt")

    assert run.status == TaskStatus.failed
    assert run.error is not None
    assert "doom loop" in run.error.lower() or "circuit" in run.error.lower()
    assert run.steps <= 5


@pytest.mark.asyncio
async def test_budget_circuit_breaker_steps_and_tokens(tmp_path: Path) -> None:
    """Exceeding max_steps or max_total_tokens fails fast with clear budget error."""
    # 1) Step budget exceeded
    cfg_steps = _make_config(tmp_path / "steps", budget=BudgetConfig(max_steps=2))
    (Path(cfg_steps.sandbox.workspace_dir) / "f.txt").write_text("ok", encoding="utf-8")
    step_provider = ReplayLLMProvider(
        responses=[
            LLMResponse(
                content="s1",
                tool_calls=[ToolCall(id="s1", name="read_file", arguments={"path": "f.txt", "start_line": 1})],
                usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                finish_reason="tool_calls",
            ),
            LLMResponse(
                content="s2",
                tool_calls=[ToolCall(id="s2", name="read_file", arguments={"path": "f.txt", "start_line": 2})],
                usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                finish_reason="tool_calls",
            ),
            LLMResponse(content="should not reach", tool_calls=[]),
        ]
    )
    runner_s, _, _ = _build_runner(cfg_steps, step_provider)
    run_s = await runner_s.run("Too many steps")
    assert run_s.status == TaskStatus.failed
    assert run_s.error and "step" in run_s.error.lower()

    # 2) Token budget exceeded
    cfg_tok = _make_config(tmp_path / "tokens", budget=BudgetConfig(max_steps=5, max_total_tokens=100))
    (Path(cfg_tok.sandbox.workspace_dir) / "f.txt").write_text("ok", encoding="utf-8")
    tok_provider = ReplayLLMProvider(
        responses=[
            LLMResponse(
                content="big token turn",
                tool_calls=[ToolCall(id="t1", name="read_file", arguments={"path": "f.txt"})],
                usage=Usage(prompt_tokens=80, completion_tokens=50, total_tokens=130),
                finish_reason="tool_calls",
            ),
            LLMResponse(content="should not reach", tool_calls=[]),
        ]
    )
    runner_t, _, _ = _build_runner(cfg_tok, tok_provider)
    run_t = await runner_t.run("Too many tokens")
    assert run_t.status == TaskStatus.failed
    assert run_t.error and "token" in run_t.error.lower()


@pytest.mark.asyncio
async def test_recording_and_replay_roundtrip(tmp_path: Path) -> None:
    """RecordingLLMProvider records a run to JSON tape that ReplayLLMProvider deterministically replays."""
    tape_path = tmp_path / "recorded_tape.json"

    # Run 1: record
    cfg1 = _make_config(tmp_path / "run1")
    (Path(cfg1.sandbox.workspace_dir) / "msg.txt").write_text("hello harness", encoding="utf-8")
    inner = ReplayLLMProvider(
        responses=[
            LLMResponse(
                content="read msg.txt",
                tool_calls=[ToolCall(id="r1", name="read_file", arguments={"path": "msg.txt"})],
                usage=Usage(prompt_tokens=20, completion_tokens=10, total_tokens=30),
                finish_reason="tool_calls",
            ),
            LLMResponse(
                content="Message says: hello harness",
                tool_calls=[],
                usage=Usage(prompt_tokens=40, completion_tokens=12, total_tokens=52),
                finish_reason="stop",
            ),
        ]
    )
    recorder = RecordingLLMProvider(inner, tape_path)
    runner1, _, _ = _build_runner(cfg1, recorder, provider_name="recorded")
    run1 = await runner1.run("Read msg.txt")

    assert run1.status == TaskStatus.completed
    assert tape_path.exists()
    tape_data = json.loads(tape_path.read_text(encoding="utf-8"))
    assert len(tape_data["turns"]) == 2

    # Run 2: replay from recorded tape in a fresh workspace
    cfg2 = _make_config(tmp_path / "run2")
    (Path(cfg2.sandbox.workspace_dir) / "msg.txt").write_text("hello harness", encoding="utf-8")
    replayer = ReplayLLMProvider.from_file(tape_path)
    runner2, _, _ = _build_runner(cfg2, replayer, provider_name="replayed")
    run2 = await runner2.run("Read msg.txt")

    assert run2.status == TaskStatus.completed
    assert run2.final_output == run1.final_output
    assert run2.steps == run1.steps
    assert run2.usage.total_tokens == run1.usage.total_tokens


@pytest.mark.asyncio
async def test_llm_and_tool_exception_handled_gracefully(tmp_path: Path) -> None:
    """Provider or tool exceptions must not crash HookContext validation and must be audited."""
    from mini_agent.providers.base import LLMProvider
    from mini_agent.tools.base import Tool
    from pydantic import BaseModel

    class _BoomProvider(LLMProvider):
        name = "boom"

        async def generate(self, messages, tools=None, temperature=None, max_tokens=None):
            raise RuntimeError("upstream 503 unavailable")

    cfg1 = _make_config(tmp_path / "llm_err")
    runner1, _, audit1 = _build_runner(cfg1, _BoomProvider(), provider_name="boom")
    run1 = await runner1.run("trigger llm error")
    assert run1.status == TaskStatus.failed
    assert run1.error and "upstream 503" in run1.error
    assert "upstream 503" in audit1.read_text(encoding="utf-8")

    class _CrashArgs(BaseModel):
        x: int = 1

    class _CrashTool(Tool):
        name = "crash_tool"
        description = "always raises"
        args_model = _CrashArgs

        async def run(self, args: _CrashArgs) -> str:
            raise ValueError("simulated tool crash")

    cfg2 = _make_config(tmp_path / "tool_err")
    provider2 = ReplayLLMProvider(
        responses=[
            LLMResponse(
                content="call crash_tool",
                tool_calls=[ToolCall(id="c1", name="crash_tool", arguments={"x": 1})],
                usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                finish_reason="tool_calls",
            ),
            LLMResponse(
                content="Handled tool failure cleanly.",
                tool_calls=[],
                usage=Usage(prompt_tokens=20, completion_tokens=8, total_tokens=28),
                finish_reason="stop",
            ),
        ]
    )
    runner2, _, audit2 = _build_runner(cfg2, provider2, provider_name="tool-err")
    runner2.tool_registry.register(_CrashTool())
    run2 = await runner2.run("trigger tool crash")
    assert run2.status == TaskStatus.completed
    assert "Handled tool failure" in run2.final_output
    assert "simulated tool crash" in audit2.read_text(encoding="utf-8")


def test_prompt_assembler_local_utc_time_and_workspace_entries(tmp_path: Path) -> None:
    """PromptAssembler injects both local & UTC time plus top-level workspace entries."""
    assembler = PromptAssembler(
        PromptConfig(
            base_path="prompts/system/base.md",
            safety_path="prompts/system/safety.md",
        )
    )

    # 1) Empty workspace (also verifies hidden / .artifacts / .tmp files are excluded)
    empty_ws = tmp_path / "empty_ws"
    empty_ws.mkdir()
    (empty_ws / ".hidden").write_text("secret", encoding="utf-8")
    (empty_ws / ".artifacts").mkdir()
    (empty_ws / "draft.tmp").write_text("tmp", encoding="utf-8")

    empty_prompt = assembler.assemble(workspace_dir=empty_ws, provider_name="minimax")
    assert "- Current local time:" in empty_prompt
    assert "- Current UTC time:" in empty_prompt
    assert "- Workspace entries: (empty)" in empty_prompt

    # 2) Non-empty workspace lists sorted files and directories (directories suffixed with '/')
    populated_ws = tmp_path / "populated_ws"
    populated_ws.mkdir()
    (populated_ws / "notes.md").write_text("hello", encoding="utf-8")
    (populated_ws / "alpha.txt").write_text("a", encoding="utf-8")
    (populated_ws / "reports").mkdir()
    (populated_ws / ".gitkeep").write_text("", encoding="utf-8")

    populated_prompt = assembler.assemble(workspace_dir=populated_ws, provider_name="minimax")
    assert "- Current local time:" in populated_prompt
    assert "- Current UTC time:" in populated_prompt
    assert "- Workspace entries: alpha.txt, notes.md, reports/" in populated_prompt
    assert ".gitkeep" not in populated_prompt


@pytest.mark.asyncio
async def test_write_file_artifacts_tracking_and_trace_audit_observability(tmp_path: Path) -> None:
    """write_file populates deduplicated artifacts; trace.jsonl and audit.jsonl record snapshots & latencies."""
    cfg = _make_config(tmp_path)
    provider = ReplayLLMProvider(
        responses=[
            LLMResponse(
                content="Create report/out.md",
                tool_calls=[
                    ToolCall(
                        id="w1",
                        name="write_file",
                        arguments={"path": "report/out.md", "content": "v1\n", "mode": "overwrite"},
                    )
                ],
                usage=Usage(prompt_tokens=40, completion_tokens=15, total_tokens=55),
                finish_reason="tool_calls",
            ),
            LLMResponse(
                content="Append to report/out.md and create second.txt",
                tool_calls=[
                    ToolCall(
                        id="w2",
                        name="write_file",
                        arguments={"path": "report/out.md", "content": "v2\n", "mode": "append"},
                    ),
                    ToolCall(
                        id="w3",
                        name="write_file",
                        arguments={"path": "second.txt", "content": "ok\n", "mode": "overwrite"},
                    ),
                ],
                usage=Usage(prompt_tokens=60, completion_tokens=20, total_tokens=80),
                finish_reason="tool_calls",
            ),
            LLMResponse(
                content="All files written.",
                tool_calls=[],
                usage=Usage(prompt_tokens=70, completion_tokens=10, total_tokens=80),
                finish_reason="stop",
            ),
        ]
    )

    runner, _, audit_path = _build_runner(cfg, provider, provider_name="obs-replay")
    run = await runner.run("Write report/out.md twice and second.txt once")

    assert run.status == TaskStatus.completed
    # Deduplicated artifacts in creation order
    assert run.artifacts == ["report/out.md", "second.txt"]

    # Verify trace.jsonl completeness and latency/duration metrics
    trace_file = Path(cfg.audit.runs_dir) / run.task_id / "trace.jsonl"
    assert trace_file.exists()
    trace_events = [
        json.loads(line)
        for line in trace_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    run_starts = [e for e in trace_events if e["event_type"] == "run_start"]
    llm_turns = [e for e in trace_events if e["event_type"] == "llm_turn"]
    tool_results = [e for e in trace_events if e["event_type"] == "tool_result"]
    run_ends = [e for e in trace_events if e["event_type"] == "run_end"]

    assert len(run_starts) == 1
    sys_prompt = run_starts[0]["payload"].get("system_prompt", "")
    assert "## Runtime Context" in sys_prompt
    assert "Workspace entries:" in sys_prompt

    assert len(llm_turns) == 3
    for ev in llm_turns:
        assert isinstance(ev["payload"].get("latency_ms"), int)
        assert ev["payload"]["latency_ms"] >= 0

    assert len(tool_results) == 3
    for ev in tool_results:
        assert isinstance(ev["payload"].get("latency_ms"), int)
        assert ev["payload"]["latency_ms"] >= 0

    assert len(run_ends) == 1
    assert run_ends[0]["payload"]["artifacts"] == ["report/out.md", "second.txt"]
    assert isinstance(run_ends[0]["payload"].get("duration_ms"), int)
    assert run_ends[0]["payload"]["duration_ms"] >= 0

    # Verify end-to-end audit.jsonl also receives latency_ms & duration_ms
    audit_events = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    audit_llm = [e for e in audit_events if e["event_type"] == "llm_turn"]
    audit_tools = [e for e in audit_events if e["event_type"] == "tool_call"]
    audit_ends = [e for e in audit_events if e["event_type"] == "run_end"]

    assert len(audit_llm) == 3
    assert all(isinstance(e["payload"].get("latency_ms"), int) and e["payload"]["latency_ms"] >= 0 for e in audit_llm)
    assert len(audit_tools) == 3
    assert all(isinstance(e["payload"].get("latency_ms"), int) and e["payload"]["latency_ms"] >= 0 for e in audit_tools)
    assert len(audit_ends) == 1
    assert isinstance(audit_ends[0]["payload"].get("duration_ms"), int)
    assert audit_ends[0]["payload"]["duration_ms"] >= 0


def test_estimate_cost_usd_custom_rates_and_minimax_defaults() -> None:
    """estimate_cost_usd prefers configured rates and includes MiniMax-M3.1-Flash reference pricing."""
    from mini_agent.config import ProviderConfig
    from mini_agent.providers.base import estimate_cost_usd

    # Built-in reference pricing for MiniMax-M3.1-Flash: $0.10/1M input, $0.40/1M output
    flash_cost = estimate_cost_usd("MiniMax-M3.1-Flash", 1_000_000, 1_000_000)
    assert flash_cost == pytest.approx(0.50)

    # Generic MiniMax fallback: $0.20/1M input, $0.80/1M output
    generic_minimax_cost = estimate_cost_usd("MiniMax-Text-01", 1_000_000, 1_000_000)
    assert generic_minimax_cost == pytest.approx(1.00)

    # Custom configured rates override built-in reference pricing
    cfg = ProviderConfig(
        type="openai_compatible",
        model="MiniMax-M3.1-Flash",
        input_cost_per_1m=2.0,
        output_cost_per_1m=6.0,
    )
    custom_cost = estimate_cost_usd(
        cfg.model,
        500_000,
        250_000,
        input_cost_per_1m=cfg.input_cost_per_1m,
        output_cost_per_1m=cfg.output_cost_per_1m,
    )
    assert custom_cost == pytest.approx(2.50)

    # Explicit zero custom rates override non-zero defaults (e.g. free/self-hosted tier)
    zero_cost = estimate_cost_usd(
        "MiniMax-M3.1-Flash",
        1_000_000,
        1_000_000,
        input_cost_per_1m=0.0,
        output_cost_per_1m=0.0,
    )
    assert zero_cost == 0.0


@pytest.mark.asyncio
async def test_openai_compat_generate_stream_chunks_tool_calls_and_400_fallback() -> None:
    """OpenAICompatProvider.generate_stream handles 400 stream_options fallback, deltas, split tool_calls & usage."""
    from types import SimpleNamespace

    import httpx
    from openai import BadRequestError

    from mini_agent.config import ProviderConfig
    from mini_agent.providers.openai_compat import OpenAICompatProvider

    chunks = [
        SimpleNamespace(
            model="MiniMax-M3.1-Flash",
            usage=None,
            choices=[
                SimpleNamespace(
                    finish_reason=None,
                    delta=SimpleNamespace(content="思考中：", tool_calls=None),
                )
            ],
        ),
        SimpleNamespace(
            model="MiniMax-M3.1-Flash",
            usage=None,
            choices=[
                SimpleNamespace(
                    finish_reason=None,
                    delta=SimpleNamespace(
                        content="准备读文件",
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="tc_stream_1",
                                function=SimpleNamespace(name="read_file", arguments='{"pa'),
                            )
                        ],
                    ),
                )
            ],
        ),
        SimpleNamespace(
            model="MiniMax-M3.1-Flash",
            usage=None,
            choices=[
                SimpleNamespace(
                    finish_reason="tool_calls",
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id=None,
                                function=SimpleNamespace(name=None, arguments='th": "notes.txt"}'),
                            )
                        ],
                    ),
                )
            ],
        ),
        SimpleNamespace(
            model="MiniMax-M3.1-Flash",
            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=40, total_tokens=140),
            choices=[],
        ),
    ]

    class _FakeStream:
        def __init__(self, items):
            self._items = items
            self.closed = False

        def __aiter__(self):
            async def _gen():
                for item in self._items:
                    yield item

            return _gen()

        async def close(self):
            self.closed = True

    fake_stream = _FakeStream(chunks)
    captured_kwargs: list[dict] = []

    class _FakeCompletions:
        async def create(self, **kwargs):
            captured_kwargs.append(dict(kwargs))
            if "stream_options" in kwargs:
                req = httpx.Request("POST", "https://api.minimax.cn/v1/chat/completions")
                resp = httpx.Response(400, request=req, json={"error": "stream_options not supported"})
                raise BadRequestError("stream_options unsupported", response=resp, body=None)
            return fake_stream

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    provider = OpenAICompatProvider(
        config=ProviderConfig(
            type="openai_compatible",
            model="MiniMax-M3.1-Flash",
            base_url="https://api.minimax.cn/v1",
        ),
        name="minimax",
        client=fake_client,  # type: ignore[arg-type]
    )

    received_deltas: list[str] = []
    result = await provider.generate_stream(
        messages=[Message(role="user", content="Read notes.txt")],
        on_delta=received_deltas.append,
    )

    assert len(captured_kwargs) == 2
    assert "stream_options" in captured_kwargs[0]
    assert "stream_options" not in captured_kwargs[1]
    assert captured_kwargs[1]["stream"] is True

    assert received_deltas == ["思考中：", "准备读文件"]
    assert result.content == "思考中：准备读文件"
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0].id == "tc_stream_1"
    assert result.tool_calls[0].name == "read_file"
    assert result.tool_calls[0].arguments == {"path": "notes.txt"}
    assert result.finish_reason == "tool_calls"
    assert result.usage.total_tokens == 140
    assert result.usage.estimated_cost_usd > 0
    assert fake_stream.closed is True


@pytest.mark.asyncio
async def test_runner_streaming_deltas_not_persisted_to_trace_or_audit(tmp_path: Path) -> None:
    """HarnessRunner streams llm_delta to event_sink without persisting llm_delta to trace.jsonl or audit.jsonl."""
    cfg = _make_config(tmp_path)
    full_reply = "这是一段用于验证端到端流式打字机分片推送与落盘防膨胀机制的完整回复内容。"
    provider = ReplayLLMProvider(
        responses=[
            LLMResponse(
                content=full_reply,
                tool_calls=[],
                usage=Usage(prompt_tokens=30, completion_tokens=45, total_tokens=75),
                finish_reason="stop",
            )
        ],
        stream_chunk_size=8,
    )

    runner, _, audit_path = _build_runner(cfg, provider, provider_name="stream-replay")
    events = []
    run = await runner.run("请回复一段测试文本", event_sink=events.append)

    assert run.status == TaskStatus.completed
    assert run.final_output == full_reply

    delta_events = [e for e in events if e.event_type == "llm_delta"]
    assert len(delta_events) >= 3
    assert "".join(e.payload["delta"] for e in delta_events) == full_reply

    # trace.jsonl must NOT contain llm_delta, only aggregated llm_turn
    trace_file = Path(cfg.audit.runs_dir) / run.task_id / "trace.jsonl"
    trace_records = [
        json.loads(line)
        for line in trace_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert all(rec["event_type"] != "llm_delta" for rec in trace_records)
    assert any(rec["event_type"] == "llm_turn" for rec in trace_records)

    # audit.jsonl must NOT contain llm_delta, only aggregated llm_turn
    audit_records = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert all(rec["event_type"] != "llm_delta" for rec in audit_records)
    assert any(rec["event_type"] == "llm_turn" for rec in audit_records)


@pytest.mark.asyncio
async def test_runner_streaming_cancel_mid_stream(tmp_path: Path) -> None:
    """Setting cancel_event mid-stream aborts token generation cleanly with TaskStatus.canceled."""
    import asyncio

    from mini_agent.providers.base import LLMProvider, emit_delta

    cancel_event = asyncio.Event()
    chunks_emitted: list[str] = []

    class _MidStreamCancelProvider(LLMProvider):
        name = "slow-stream"

        async def generate(self, messages, tools=None, temperature=None, max_tokens=None):
            raise AssertionError("generate_stream should be used")

        async def generate_stream(
            self, messages, tools=None, temperature=None, max_tokens=None, on_delta=None
        ):
            for idx in range(1, 20):
                piece = f"chunk-{idx} "
                chunks_emitted.append(piece)
                await emit_delta(on_delta, piece)
                if idx == 2:
                    cancel_event.set()
                await asyncio.sleep(0.05)
            return LLMResponse(content="should never complete", tool_calls=[])

    cfg = _make_config(tmp_path)
    runner, _, _ = _build_runner(cfg, _MidStreamCancelProvider(), provider_name="slow-stream")
    events = []
    run = await runner.run("Stream until canceled", cancel_event=cancel_event, event_sink=events.append)

    assert run.status == TaskStatus.canceled
    assert len(chunks_emitted) < 10
    assert any(e.event_type == "llm_delta" for e in events)
    assert any(e.event_type == "run_canceled" for e in events)



