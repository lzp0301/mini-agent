"""Integration tests for FastAPI HTTP API (including SSE & cancel) and Typer CLI."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import yaml
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from mini_agent.config import (
    AppConfig,
    AuditConfig,
    PromptConfig,
    SandboxConfig,
    SecurityConfig,
)
from mini_agent.core.models import LLMResponse, Message, ToolCall, Usage
from mini_agent.entry.api import create_app
from mini_agent.entry.cli import app as cli_app
from mini_agent.harness.replay import ReplayLLMProvider
from mini_agent.providers.base import LLMProvider

FIXTURE_TAPE = Path(__file__).resolve().parent.parent / "evals" / "fixtures" / "offline_react_tape.json"


def _make_isolated_config(tmp_path: Path) -> AppConfig:
    ws = tmp_path / "workspace"
    logs = tmp_path / "logs"
    ws.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    return AppConfig(
        sandbox=SandboxConfig(workspace_dir=str(ws)),
        audit=AuditConfig(
            log_path=str(logs / "audit.jsonl"),
            runs_dir=str(logs / "runs"),
        ),
        prompts=PromptConfig(
            base_path="prompts/system/base.md",
            safety_path="prompts/system/safety.md",
        ),
        # 单测关闭 API 鉴权（否则 create_app 会因 api_keys 为空而 fail-closed 拒绝启动）；
        # 鉴权本身由 tests/test_auth.py 覆盖。
        security=SecurityConfig(require_auth=False),
    )


class _SlowCancelableProvider(LLMProvider):
    """Provider that pauses on each turn so cancel endpoints can be deterministically tested."""

    name = "slow-test"

    def __init__(self, delay_seconds: float = 0.25) -> None:
        self.delay_seconds = delay_seconds
        self.calls = 0

    async def generate(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        self.calls += 1
        await asyncio.sleep(self.delay_seconds)
        return LLMResponse(
            content=f"step {self.calls}",
            tool_calls=[
                ToolCall(
                    id=f"slow_{self.calls}",
                    name="write_file",
                    arguments={"path": f"step_{self.calls}.txt", "content": "tick", "mode": "overwrite"},
                )
            ],
            usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            finish_reason="tool_calls",
        )


def test_api_health_tasks_and_sse_events(tmp_path: Path) -> None:
    """Test /health, POST /v1/tasks, GET /v1/tasks/{id}, and SSE /events with ReplayLLMProvider."""
    cfg = _make_isolated_config(tmp_path)
    ws = Path(cfg.sandbox.workspace_dir)
    (ws / "sales.csv").write_text(
        "product,quarter,revenue\nAlpha,Q1,120\nBeta,Q1,80\nAlpha,Q2,150\n",
        encoding="utf-8",
    )

    provider = ReplayLLMProvider.from_file(FIXTURE_TAPE)
    api_app = create_app(config=cfg, llm_provider_instance=provider)

    with TestClient(api_app) as client:
        # 1) Health endpoint
        health_resp = client.get("/health")
        assert health_resp.status_code == 200
        health = health_resp.json()
        assert health["status"] == "ok"
        assert "read_file" in health["tools"]
        assert "write_file" in health["tools"]
        assert "http_request" in health["tools"]
        assert "web_search" not in health["tools"]

        # 2) Submit task with wait=True
        create_resp = client.post(
            "/v1/tasks",
            json={"prompt": "Summarize sales.csv into report/summary.md", "wait": True},
        )
        assert create_resp.status_code == 200
        task = create_resp.json()
        task_id = task["task_id"]
        assert task["status"] == "completed"
        assert "350" in task["final_output"]
        assert (ws / "report/summary.md").exists()

        # 3) Query task by ID (and verify 404 on unknown ID)
        get_resp = client.get(f"/v1/tasks/{task_id}")
        assert get_resp.status_code == 200
        assert get_resp.json()["task_id"] == task_id
        assert get_resp.json()["status"] == "completed"

        missing_resp = client.get("/v1/tasks/nonexistent_id")
        assert missing_resp.status_code == 404

        # 4) Stream SSE events for the task
        with client.stream("GET", f"/v1/tasks/{task_id}/events") as sse_resp:
            assert sse_resp.status_code == 200
            assert "text/event-stream" in sse_resp.headers["content-type"]
            body = "".join(sse_resp.iter_text())

        event_lines = [line for line in body.splitlines() if line.startswith("event:")]
        data_lines = [line for line in body.splitlines() if line.startswith("data:")]
        assert len(event_lines) >= 2
        assert len(data_lines) >= 2
        first_payload = json.loads(data_lines[0].removeprefix("data:").strip())
        assert first_payload["trace_id"] == task_id

        tool_results = [
            json.loads(line.removeprefix("data:").strip())["payload"]
            for line in data_lines
            if json.loads(line.removeprefix("data:").strip())["event_type"] == "tool_result"
        ]
        by_tool = {item["tool_name"]: item for item in tool_results}
        assert "read_file" in by_tool
        assert "write_file" in by_tool
        assert by_tool["read_file"]["metadata"]["path"] == "sales.csv"
        assert by_tool["read_file"]["metadata"]["start_line"] == 1
        assert by_tool["read_file"]["metadata"]["lines_returned"] == 4
        assert by_tool["write_file"]["metadata"]["path"] == "report/summary.md"
        assert by_tool["write_file"]["metadata"]["bytes_written"] > 0


def test_api_cancel_running_task(tmp_path: Path) -> None:
    """Submitting an async task and calling POST /v1/tasks/{id}/cancel transitions it to canceled."""
    cfg = _make_isolated_config(tmp_path)
    slow_provider = _SlowCancelableProvider(delay_seconds=0.15)
    api_app = create_app(config=cfg, llm_provider_instance=slow_provider)

    with TestClient(api_app) as client:
        submit_resp = client.post(
            "/v1/tasks",
            json={"prompt": "Run many slow steps", "wait": False},
        )
        assert submit_resp.status_code == 200
        task_id = submit_resp.json()["task_id"]

        cancel_resp = client.post(f"/v1/tasks/{task_id}/cancel")
        assert cancel_resp.status_code == 200

        # Consume SSE stream until task terminates
        with client.stream("GET", f"/v1/tasks/{task_id}/events") as sse_resp:
            assert sse_resp.status_code == 200
            _ = "".join(sse_resp.iter_text())

        final_resp = client.get(f"/v1/tasks/{task_id}")
        assert final_resp.status_code == 200
        assert final_resp.json()["status"] == "canceled"


def test_cli_run_with_offline_replay(tmp_path: Path) -> None:
    """Test `mini-agent run --replay` end-to-end via Typer CliRunner."""
    ws = tmp_path / "workspace"
    logs = tmp_path / "logs"
    ws.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    (ws / "sales.csv").write_text(
        "product,quarter,revenue\nAlpha,Q1,120\nBeta,Q1,80\nAlpha,Q2,150\n",
        encoding="utf-8",
    )

    cfg_path = tmp_path / "test_config.yaml"
    cfg_dict = {
        "default_provider": "openai",
        "sandbox": {"workspace_dir": str(ws)},
        "audit": {
            "log_path": str(logs / "audit.jsonl"),
            "runs_dir": str(logs / "runs"),
        },
        "prompts": {
            "base_path": str(Path("prompts/system/base.md").resolve()),
            "safety_path": str(Path("prompts/system/safety.md").resolve()),
        },
    }
    cfg_path.write_text(yaml.safe_dump(cfg_dict, sort_keys=False), encoding="utf-8")

    runner = CliRunner()
    result = runner.invoke(
        cli_app,
        [
            "run",
            "请汇总 sales.csv 并写入 report/summary.md",
            "--config",
            str(cfg_path),
            "--replay",
            str(FIXTURE_TAPE),
        ],
    )

    assert result.exit_code == 0, f"CLI failed:\n{result.stdout}"
    assert "350" in result.stdout or "summary.md" in result.stdout
    assert (ws / "report/summary.md").exists()
    assert "350" in (ws / "report/summary.md").read_text(encoding="utf-8")


def test_api_web_ui_and_meta_security(tmp_path: Path) -> None:
    """Test GET / Web UI safety (no external CDN, no innerHTML) and GET /v1/meta redaction."""
    import re

    cfg = _make_isolated_config(tmp_path)
    provider = ReplayLLMProvider.from_file(FIXTURE_TAPE)
    api_app = create_app(config=cfg, llm_provider_instance=provider)

    with TestClient(api_app) as client:
        # 1) GET / returns self-contained HTML without external CDN or innerHTML
        ui_resp = client.get("/")
        assert ui_resp.status_code == 200
        assert "text/html" in ui_resp.headers["content-type"]
        html = ui_resp.text
        assert "<!DOCTYPE html>" in html or "<html" in html
        assert "mini-agent" in html
        assert "llm_delta" in html
        assert "innerHTML" not in html
        assert "outerHTML" not in html
        assert not re.search(r'<script[^>]+src\s*=\s*["\']https?://', html, re.IGNORECASE)
        assert not re.search(r'<link[^>]+href\s*=\s*["\']https?://', html, re.IGNORECASE)

        # 2) GET /v1/meta exposes only safe provider summary and tools list
        meta_resp = client.get("/v1/meta")
        assert meta_resp.status_code == 200
        meta = meta_resp.json()
        assert meta["default_provider"] == cfg.default_provider
        assert isinstance(meta["providers"], list) and len(meta["providers"]) >= 1
        assert "read_file" in meta["tools"]
        assert "write_file" in meta["tools"]
        assert "http_request" in meta["tools"]

        for p in meta["providers"]:
            assert set(p.keys()) == {"name", "type", "model"}
            assert "api_key" not in p
            assert "api_key_env" not in p
        raw_meta_text = json.dumps(meta).lower()
        assert "api_key" not in raw_meta_text


def test_api_workspace_file_preview_and_sandbox_protection(tmp_path: Path) -> None:
    """Test GET /v1/workspace/files/{path}: normal, 404, traversal 403, symlink escape 403, >128KiB truncation."""
    cfg = _make_isolated_config(tmp_path)
    ws = Path(cfg.sandbox.workspace_dir)
    (ws / "notes").mkdir(parents=True, exist_ok=True)
    (ws / "notes" / "hello.txt").write_text("hello sandbox preview\n", encoding="utf-8")

    # Outside file & symlink pointing outside workspace
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")
    escape_link = ws / "escape_link.txt"
    escape_link.symlink_to(outside_secret)

    # Large file exceeding 128 KiB (200 KiB)
    large_size = 200 * 1024
    (ws / "big.txt").write_text("A" * large_size, encoding="utf-8")

    provider = ReplayLLMProvider.from_file(FIXTURE_TAPE)
    api_app = create_app(config=cfg, llm_provider_instance=provider)

    with TestClient(api_app) as client:
        # 1) Normal workspace file read -> 200 + nosniff
        ok_resp = client.get("/v1/workspace/files/notes/hello.txt")
        assert ok_resp.status_code == 200
        assert ok_resp.headers.get("x-content-type-options") == "nosniff"
        assert "text/plain" in ok_resp.headers.get("content-type", "")
        assert "hello sandbox preview" in ok_resp.text

        # 2) Non-existent file -> 404
        missing_resp = client.get("/v1/workspace/files/does_not_exist.txt")
        assert missing_resp.status_code == 404

        # 3) Path traversal attempts -> 403
        for malicious in (
            "/v1/workspace/files/..%2F..%2Fetc%2Fpasswd",
            "/v1/workspace/files/..%2Foutside_secret.txt",
            "/v1/workspace/files/notes/..%2F..%2Foutside_secret.txt",
        ):
            trav_resp = client.get(malicious)
            assert trav_resp.status_code == 403, f"Expected 403 for {malicious}, got {trav_resp.status_code}"
            assert "TOP_SECRET_OUTSIDE" not in trav_resp.text

        # 4) Symlink pointing outside workspace -> 403
        sym_resp = client.get("/v1/workspace/files/escape_link.txt")
        assert sym_resp.status_code == 403
        assert "TOP_SECRET_OUTSIDE" not in sym_resp.text

        # 5) Oversized (>128 KiB) file safely truncated
        big_resp = client.get("/v1/workspace/files/big.txt")
        assert big_resp.status_code == 200
        assert big_resp.headers.get("x-content-type-options") == "nosniff"
        assert len(big_resp.text.encode("utf-8")) < large_size
        assert "截断" in big_resp.text or "131072" in big_resp.text


def test_api_sse_live_llm_delta_and_history_exclusion(tmp_path: Path) -> None:
    """Live SSE /events delivers llm_delta tokens while TaskManager excludes llm_delta from history."""
    from mini_agent.providers.base import emit_delta

    pieces = ["Hello ", "streaming ", "token ", "world!"]
    full_text = "".join(pieces)

    class _PacedStreamProvider(LLMProvider):
        name = "paced-stream"

        async def generate(
            self,
            messages: list[Message],
            tools: list[dict[str, Any]] | None = None,
            temperature: float | None = None,
            max_tokens: int | None = None,
        ) -> LLMResponse:
            return LLMResponse(content=full_text, tool_calls=[])

        async def generate_stream(
            self,
            messages: list[Message],
            tools: list[dict[str, Any]] | None = None,
            temperature: float | None = None,
            max_tokens: int | None = None,
            on_delta=None,
        ) -> LLMResponse:
            # Brief pause so TestClient SSE subscriber attaches before tokens stream
            await asyncio.sleep(0.08)
            for chunk in pieces:
                await emit_delta(on_delta, chunk)
                await asyncio.sleep(0.02)
            return LLMResponse(
                content=full_text,
                tool_calls=[],
                usage=Usage(prompt_tokens=15, completion_tokens=10, total_tokens=25),
                finish_reason="stop",
            )

    cfg = _make_isolated_config(tmp_path)
    api_app = create_app(config=cfg, llm_provider_instance=_PacedStreamProvider())

    with TestClient(api_app) as client:
        submit_resp = client.post(
            "/v1/tasks",
            json={"prompt": "Stream a greeting", "wait": False},
        )
        assert submit_resp.status_code == 200
        task_id = submit_resp.json()["task_id"]

        with client.stream("GET", f"/v1/tasks/{task_id}/events") as sse_resp:
            assert sse_resp.status_code == 200
            assert "text/event-stream" in sse_resp.headers["content-type"]
            raw_sse = "".join(sse_resp.iter_text())

        # Parse SSE blocks ("event: <type>\ndata: <json>\n\n")
        live_events: list[tuple[str, dict[str, Any]]] = []
        current_type = ""
        for line in raw_sse.splitlines():
            if line.startswith("event:"):
                current_type = line.removeprefix("event:").strip()
            elif line.startswith("data:"):
                payload = json.loads(line.removeprefix("data:").strip())
                live_events.append((current_type, payload))

        delta_chunks = [
            ev["payload"]["delta"]
            for etype, ev in live_events
            if etype == "llm_delta"
        ]
        assert delta_chunks == pieces
        assert any(etype == "llm_turn" for etype, _ in live_events)
        assert any(etype == "run_end" for etype, _ in live_events)

        # Verify TaskManager history does NOT retain llm_delta (memory safety)
        tm = api_app.state.task_manager
        history = tm._entries[task_id].events
        assert all(ev.event_type != "llm_delta" for ev in history)
        assert any(ev.event_type == "llm_turn" for ev in history)

        # Late subscriber replay should also receive no llm_delta
        with client.stream("GET", f"/v1/tasks/{task_id}/events") as replay_resp:
            assert replay_resp.status_code == 200
            replay_sse = "".join(replay_resp.iter_text())
        assert "event: llm_delta" not in replay_sse
        assert "event: llm_turn" in replay_sse


def test_openai_compat_reasoning_extraction_and_think_stream_splitting() -> None:
    """OpenAICompatProvider extracts reasoning_content/reasoning_details and splits <think> across chunks."""
    from types import SimpleNamespace

    from mini_agent.config import ProviderConfig
    from mini_agent.providers.openai_compat import (
        OpenAICompatProvider,
        _ThinkTagStreamSplitter,
        _extract_reasoning_text,
        _split_think_tags,
    )

    assert _extract_reasoning_text(SimpleNamespace(reasoning_content="abc")) == "abc"
    assert (
        _extract_reasoning_text(
            SimpleNamespace(model_extra={"reasoning_details": [{"text": "part1"}, {"content": "part2"}]})
        )
        == "part1part2"
    )
    assert _split_think_tags("<think>step 1\nstep 2</think>\nFinal **answer**") == (
        "step 1\nstep 2",
        "Final **answer**",
    )

    splitter = _ThinkTagStreamSplitter()
    streamed = []
    for chunk in ["<thi", "nk>think ", "line</th", "ink>\n\nHello **world**"]:
        streamed.extend(splitter.feed(chunk))
    streamed.extend(splitter.flush())
    reasoning_out = "".join(t for k, t in streamed if k == "reasoning")
    content_out = "".join(t for k, t in streamed if k == "content")
    assert reasoning_out == "think line"
    assert content_out.strip() == "Hello **world**"

    # End-to-end mocked AsyncOpenAI stream with reasoning_content + content
    class _FakeStream:
        def __init__(self, chunks: list[Any]) -> None:
            self._chunks = chunks

        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            for c in self._chunks:
                yield c

        async def close(self) -> None:
            return None

    fake_chunks = [
        SimpleNamespace(
            model="MiniMax-M3.1-Flash",
            usage=None,
            choices=[SimpleNamespace(finish_reason=None, delta=SimpleNamespace(content=None, reasoning_content="先思考", tool_calls=None))],
        ),
        SimpleNamespace(
            model="MiniMax-M3.1-Flash",
            usage=None,
            choices=[SimpleNamespace(finish_reason=None, delta=SimpleNamespace(content=None, reasoning_content="再作答", tool_calls=None))],
        ),
        SimpleNamespace(
            model="MiniMax-M3.1-Flash",
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=20, total_tokens=30),
            choices=[SimpleNamespace(finish_reason="stop", delta=SimpleNamespace(content="最终结果", tool_calls=None))],
        ),
    ]

    class _FakeClient:
        class chat:
            class completions:
                @staticmethod
                async def create(**_kwargs):
                    return _FakeStream(fake_chunks)

    provider = OpenAICompatProvider(
        config=ProviderConfig(type="openai_compatible", model="MiniMax-M3.1-Flash"),
        client=_FakeClient(),  # type: ignore[arg-type]
    )
    r_chunks: list[str] = []
    c_chunks: list[str] = []
    resp = asyncio.run(
        provider.generate_stream(
            messages=[Message(role="user", content="hi")],
            on_delta=c_chunks.append,
            on_reasoning_delta=r_chunks.append,
        )
    )
    assert r_chunks == ["先思考", "再作答"]
    assert c_chunks == ["最终结果"]
    assert resp.reasoning == "先思考再作答"
    assert resp.content == "最终结果"


def test_api_sse_live_reasoning_delta_and_history_exclusion(tmp_path: Path) -> None:
    """Live SSE /events delivers llm_reasoning_delta while TaskManager excludes it from history and keeps reasoning_preview."""
    from mini_agent.providers.base import emit_delta

    r_pieces = ["分析需求...\n", "得出最后结论。"]
    c_pieces = ["**回答完成**"]

    class _ReasoningStreamProvider(LLMProvider):
        name = "reasoning-stream"

        async def generate(
            self,
            messages: list[Message],
            tools: list[dict[str, Any]] | None = None,
            temperature: float | None = None,
            max_tokens: int | None = None,
        ) -> LLMResponse:
            return LLMResponse(content="".join(c_pieces), reasoning="".join(r_pieces), tool_calls=[])

        async def generate_stream(
            self,
            messages: list[Message],
            tools: list[dict[str, Any]] | None = None,
            temperature: float | None = None,
            max_tokens: int | None = None,
            on_delta=None,
            on_reasoning_delta=None,
        ) -> LLMResponse:
            await asyncio.sleep(0.08)
            for chunk in r_pieces:
                await emit_delta(on_reasoning_delta, chunk)
                await asyncio.sleep(0.02)
            for chunk in c_pieces:
                await emit_delta(on_delta, chunk)
                await asyncio.sleep(0.02)
            return LLMResponse(
                content="".join(c_pieces),
                reasoning="".join(r_pieces),
                tool_calls=[],
                usage=Usage(prompt_tokens=15, completion_tokens=20, total_tokens=35),
                finish_reason="stop",
            )

    cfg = _make_isolated_config(tmp_path)
    api_app = create_app(config=cfg, llm_provider_instance=_ReasoningStreamProvider())

    with TestClient(api_app) as client:
        submit_resp = client.post("/v1/tasks", json={"prompt": "Think and reply", "wait": False})
        assert submit_resp.status_code == 200
        task_id = submit_resp.json()["task_id"]

        with client.stream("GET", f"/v1/tasks/{task_id}/events") as sse_resp:
            assert sse_resp.status_code == 200
            raw_sse = "".join(sse_resp.iter_text())

        live_events: list[tuple[str, dict[str, Any]]] = []
        current_type = ""
        for line in raw_sse.splitlines():
            if line.startswith("event:"):
                current_type = line.removeprefix("event:").strip()
            elif line.startswith("data:"):
                live_events.append((current_type, json.loads(line.removeprefix("data:").strip())))

        reasoning_chunks = [
            ev["payload"]["delta"]
            for etype, ev in live_events
            if etype == "llm_reasoning_delta"
        ]
        assert reasoning_chunks == r_pieces
        turn_events = [ev for etype, ev in live_events if etype == "llm_turn"]
        assert turn_events and turn_events[0]["payload"]["reasoning_preview"] == "".join(r_pieces)

        tm = api_app.state.task_manager
        history = tm._entries[task_id].events
        assert all(ev.event_type != "llm_reasoning_delta" for ev in history)
        assert any(ev.event_type == "llm_turn" for ev in history)

        with client.stream("GET", f"/v1/tasks/{task_id}/events") as replay_resp:
            assert replay_resp.status_code == 200
            replay_sse = "".join(replay_resp.iter_text())
        assert "event: llm_reasoning_delta" not in replay_sse
        assert "reasoning_preview" in replay_sse


def test_api_sse_tool_result_preview_limit_and_denied_metadata(tmp_path: Path) -> None:
    """SSE tool_result events carry up to 2000 chars in content_preview and include tool metadata."""
    cfg = _make_isolated_config(tmp_path)
    ws = Path(cfg.sandbox.workspace_dir)
    (ws / "long.txt").write_text("X" * 2500 + "\n", encoding="utf-8")

    class _ToolMetadataProvider(LLMProvider):
        name = "tool-metadata-test"

        def __init__(self) -> None:
            self.turn = 0

        async def generate(
            self,
            messages: list[Message],
            tools: list[dict[str, Any]] | None = None,
            temperature: float | None = None,
            max_tokens: int | None = None,
        ) -> LLMResponse:
            self.turn += 1
            if self.turn == 1:
                return LLMResponse(
                    content="Reading long.txt and checking sandbox path.",
                    tool_calls=[
                        ToolCall(id="call_long", name="read_file", arguments={"path": "long.txt"}),
                        ToolCall(id="call_deny", name="read_file", arguments={"path": "../../etc/passwd"}),
                    ],
                    usage=Usage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
                    finish_reason="tool_calls",
                )
            return LLMResponse(
                content="Done.",
                tool_calls=[],
                usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                finish_reason="stop",
            )

    api_app = create_app(config=cfg, llm_provider_instance=_ToolMetadataProvider())
    with TestClient(api_app) as client:
        create_resp = client.post("/v1/tasks", json={"prompt": "Read files", "wait": True})
        assert create_resp.status_code == 200
        task_id = create_resp.json()["task_id"]

        with client.stream("GET", f"/v1/tasks/{task_id}/events") as sse_resp:
            assert sse_resp.status_code == 200
            raw_sse = "".join(sse_resp.iter_text())

    tool_results: list[dict[str, Any]] = []
    for line in raw_sse.splitlines():
        if line.startswith("data:"):
            ev = json.loads(line.removeprefix("data:").strip())
            if ev["event_type"] == "tool_result":
                tool_results.append(ev["payload"])

    by_id = {item["tool_call_id"]: item for item in tool_results}
    assert len(by_id["call_long"]["content_preview"]) == 2000
    assert by_id["call_long"]["metadata"]["start_line"] == 1
    assert by_id["call_long"]["metadata"]["lines_returned"] == 1
    assert by_id["call_long"]["metadata"]["truncated"] is False

    assert by_id["call_deny"]["is_error"] is True
    assert by_id["call_deny"]["metadata"].get("denied") or by_id["call_deny"]["metadata"].get("sandbox_violation")




