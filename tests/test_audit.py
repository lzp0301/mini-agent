"""L1 unit tests for audit redactor, AuditLogger, and AuditHook."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from mini_agent.audit.hook import AuditHook
from mini_agent.audit.logger import AuditLogger
from mini_agent.audit.redactor import REDACTED, redact_data, redact_string
from mini_agent.config import SandboxConfig
from mini_agent.core.models import LLMResponse, ToolCall, ToolResult, Usage
from mini_agent.harness.hooks import HookContext, HookPipeline
from mini_agent.sandbox.filesystem import FilesystemSandbox
from mini_agent.sandbox.hook import SandboxHook
from mini_agent.sandbox.network import NetworkSandbox


def test_redactor_masks_dict_keys_and_preserves_usage_counters() -> None:
    raw = {
        "headers": {
            "Authorization": "Bearer super-secret-jwt",
            "Cookie": "session=abc123",
            "Set-Cookie": "sid=xyz; HttpOnly",
            "X-API-Key": "my-key-999",
            "Content-Type": "application/json",
        },
        "nested": [
            {
                "api_key": "k1",
                "apikey": "k2",
                "access_token": "tok-123",
                "token": "tok-456",
                "client_secret": "sec-789",
                "Password": "hunter2",
            }
        ],
        "usage": {
            "prompt_tokens": 120,
            "completion_tokens": 45,
            "total_tokens": 165,
            "estimated_cost_usd": 0.001,
        },
    }

    cleaned = redact_data(raw)
    assert cleaned["headers"]["Authorization"] == REDACTED
    assert cleaned["headers"]["Cookie"] == REDACTED
    assert cleaned["headers"]["Set-Cookie"] == REDACTED
    assert cleaned["headers"]["X-API-Key"] == REDACTED
    assert cleaned["headers"]["Content-Type"] == "application/json"

    nested = cleaned["nested"][0]
    for key in ("api_key", "apikey", "access_token", "token", "client_secret", "Password"):
        assert nested[key] == REDACTED

    # LLM accounting token counts must NOT be redacted
    assert cleaned["usage"]["prompt_tokens"] == 120
    assert cleaned["usage"]["completion_tokens"] == 45
    assert cleaned["usage"]["total_tokens"] == 165


def test_redactor_masks_inline_strings() -> None:
    text = (
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.secret\n"
        "Cookie: sid=mysecretcookie\n"
        "url=https://api.example.com?api_key=tvly-abcdef1234567890&password=my_pw\n"
        "key=sk-proj-1234567890abcdef123456"
    )
    redacted = redact_string(text)
    assert "eyJhbGciOiJIUzI1NiJ9" not in redacted
    assert "mysecretcookie" not in redacted
    assert "tvly-abcdef1234567890" not in redacted
    assert "my_pw" not in redacted
    assert "sk-proj-1234567890abcdef123456" not in redacted
    assert REDACTED in redacted


def test_audit_logger_rejects_log_inside_workspace(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    with pytest.raises(ValueError, match="must not reside inside workspace"):
        AuditLogger(ws / "audit.jsonl", workspace_dir=ws)


@pytest.mark.asyncio
async def test_audit_logger_append_only_thread_and_async_safe(tmp_path: Path) -> None:
    log_path = tmp_path / "logs" / "audit.jsonl"
    logger = AuditLogger(log_path, workspace_dir=tmp_path / "workspace")

    # Concurrent thread writes
    def _write_sync(idx: int) -> None:
        logger.log(
            "tool_call",
            trace_id="trace-thread",
            step=idx,
            payload={"Authorization": f"Bearer tok-{idx}", "idx": idx},
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(_write_sync, range(20)))

    # Concurrent coroutine writes
    await asyncio.gather(
        *(
            logger.alog("llm_turn", trace_id="trace-async", step=i, payload={"api_key": f"secret-{i}"})
            for i in range(10)
        )
    )

    raw_text = log_path.read_text(encoding="utf-8")
    assert "Bearer tok-" not in raw_text
    assert "secret-0" not in raw_text

    lines = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
    assert len(lines) == 30
    assert len(logger.read_events(trace_id="trace-thread")) == 20
    assert len(logger.read_events(trace_id="trace-async")) == 10


@pytest.mark.asyncio
async def test_audit_hook_records_full_lifecycle_and_sandbox_denials(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    log_path = tmp_path / "logs" / "audit.jsonl"
    cfg = SandboxConfig(workspace_dir=str(ws))

    fs = FilesystemSandbox(ws)
    net = NetworkSandbox(cfg)
    audit_logger = AuditLogger(log_path, workspace_dir=ws)

    sandbox_hook = SandboxHook(fs_sandbox=fs, net_sandbox=net, config=cfg)
    audit_hook = AuditHook(logger=audit_logger)
    assert audit_hook.priority == 900

    pipeline = HookPipeline([audit_hook, sandbox_hook])

    # 1. run_start
    ctx = HookContext(trace_id="trace-1", step=0, provider_name="openai")
    await pipeline.run_before_run(ctx)

    # 2. llm_turn
    ctx.step = 1
    ctx.llm_response = LLMResponse(
        content="Checking metadata...",
        tool_calls=[
            ToolCall(
                id="tc-deny",
                name="http_request",
                arguments={
                    "method": "GET",
                    "url": "http://169.254.169.254/latest/meta-data",
                    "headers": {"Authorization": "Bearer leak-me"},
                },
            )
        ],
        usage=Usage(prompt_tokens=50, completion_tokens=15, total_tokens=65),
        raw_model="gpt-4o-mini",
    )
    ctx.usage = ctx.llm_response.usage
    ctx.metadata["latency_ms"] = 412
    await pipeline.run_after_llm(ctx)

    # 3. denied tool_call (SandboxHook denies at priority 10, AuditHook observes at priority 900)
    deny_ctx = HookContext(
        trace_id="trace-1",
        step=1,
        provider_name="openai",
        tool_call=ctx.llm_response.tool_calls[0],
    )
    decision = await pipeline.run_before_tool(deny_ctx)
    assert decision.action == "deny"

    # 4. allowed tool_call
    allow_ctx = HookContext(
        trace_id="trace-1",
        step=2,
        provider_name="openai",
        tool_call=ToolCall(id="tc-ok", name="write_file", arguments={"path": "out.txt", "content": "hi"}),
    )
    allow_decision = await pipeline.run_before_tool(allow_ctx)
    assert allow_decision.action == "allow"
    allow_ctx.tool_result = ToolResult(tool_call_id="tc-ok", name="write_file", content="Wrote 2 bytes")
    allow_ctx.metadata["latency_ms"] = 18
    await pipeline.run_after_tool(allow_ctx)

    # 5. error & run_end
    err_ctx = HookContext(trace_id="trace-1", step=2, provider_name="openai", error="simulated error")
    await pipeline.run_on_error(err_ctx)
    ctx.metadata["duration_ms"] = 950
    await pipeline.run_after_run(ctx)

    events = audit_logger.read_events(trace_id="trace-1")
    event_types = [e["event_type"] for e in events]
    assert event_types == ["run_start", "llm_turn", "tool_call", "tool_call", "error", "run_end"]

    # Check llm_turn latency_ms
    llm_entry = events[1]
    assert llm_entry["payload"]["latency_ms"] == 412

    # Check denied tool_call audit entry
    denied_entry = events[2]
    assert denied_entry["payload"]["tool_name"] == "http_request"
    assert denied_entry["payload"]["sandbox_decision"] == "deny"
    assert denied_entry["payload"]["reason"] != ""
    # Authorization header must be redacted in persisted audit log
    assert denied_entry["payload"]["arguments"]["headers"]["Authorization"] == REDACTED
    assert "leak-me" not in log_path.read_text(encoding="utf-8")

    # Check allowed tool_call audit entry
    allowed_entry = events[3]
    assert allowed_entry["payload"]["tool_name"] == "write_file"
    assert allowed_entry["payload"]["sandbox_decision"] == "allow"
    assert allowed_entry["payload"]["latency_ms"] == 18

    # Check run_end duration_ms
    end_entry = events[5]
    assert end_entry["payload"]["duration_ms"] == 950
