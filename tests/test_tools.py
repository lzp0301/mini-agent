"""L1 unit tests for ToolRegistry, built-in tools, and conditional web_search registration."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import BaseModel, Field

from mini_agent.config import AppConfig, SandboxConfig, ToolsConfig, WebSearchConfig
from mini_agent.core.models import ToolResult
from mini_agent.sandbox.filesystem import FilesystemSandbox
from mini_agent.sandbox.network import NetworkSandbox
from mini_agent.tools.base import Tool, ToolProvider
from mini_agent.tools.builtin import BuiltinToolProvider, build_default_registry
from mini_agent.tools.http_request import HTTPRequestTool
from mini_agent.tools.read_file import ReadFileTool
from mini_agent.tools.registry import ToolRegistry
from mini_agent.tools.web_search import (
    BraveSearchBackend,
    SearXNGSearchBackend,
    TavilySearchBackend,
    WebSearchTool,
)
from mini_agent.tools.write_file import WriteFileTool


# ---------------------------------------------------------------------------
# Tool / ToolRegistry / ToolProvider (MCP-ready) tests
# ---------------------------------------------------------------------------


class _EchoArgs(BaseModel):
    text: str = Field(..., description="Text to echo")


class _EchoTool(Tool):
    name = "echo"
    description = "Echo input text"
    args_model = _EchoArgs
    source = "mcp:demo"

    async def run(self, args: _EchoArgs) -> ToolResult:
        return ToolResult(tool_call_id="", name=self.name, content=args.text)


class _DummyMCPProvider(ToolProvider):
    source_name = "mcp:demo"

    async def list_tools(self) -> list[Tool]:
        return [_EchoTool()]


@pytest.mark.asyncio
async def test_registry_provider_and_schema_generation() -> None:
    registry = ToolRegistry()
    registered = await registry.register_provider(_DummyMCPProvider())
    assert len(registered) == 1
    assert "echo" in registry

    spec = registry.list_specs()[0]
    assert spec.name == "echo"
    assert spec.source == "mcp:demo"
    assert "text" in spec.input_schema["properties"]

    openai_schema = registry.openai_tools_schema()
    assert openai_schema[0]["type"] == "function"
    assert openai_schema[0]["function"]["name"] == "echo"
    assert "text" in openai_schema[0]["function"]["parameters"]["properties"]

    tool = registry.get("echo")
    assert tool is not None
    res = await tool.execute({"text": "hello"}, tool_call_id="call-1")
    assert res.is_error is False
    assert res.content == "hello"
    assert res.tool_call_id == "call-1"

    bad = await tool.execute({}, tool_call_id="call-2")
    assert bad.is_error is True


# ---------------------------------------------------------------------------
# read_file & write_file tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_write_and_read_file_tools(tmp_path: Path) -> None:
    fs = FilesystemSandbox(tmp_path / "ws", max_file_bytes=4096)
    writer = WriteFileTool(fs)
    reader = ReadFileTool(fs, max_read_bytes=64)

    # Atomic overwrite with automatic parent dir creation
    w1 = await writer.execute(
        {"path": "sub/dir/report.txt", "content": "line1\nline2\nline3\n", "mode": "overwrite"}
    )
    assert w1.is_error is False
    # Ensure no leftover temp files in directory
    entries = [p.name for p in (fs.workspace_root / "sub" / "dir").iterdir()]
    assert entries == ["report.txt"]

    # Append mode
    w2 = await writer.execute({"path": "sub/dir/report.txt", "content": "line4\n", "mode": "append"})
    assert w2.is_error is False

    # Range read
    r1 = await reader.execute({"path": "sub/dir/report.txt", "start_line": 2, "end_line": 3})
    assert r1.is_error is False
    assert "2: line2" in r1.content
    assert "3: line3" in r1.content
    assert "line1" not in r1.content
    assert "line4" not in r1.content

    # Truncation when exceeding max_read_bytes
    w_big = await writer.execute({"path": "big.txt", "content": "abcdefghij\n" * 20})
    assert w_big.is_error is False
    r_big = await reader.execute({"path": "big.txt"})
    assert r_big.is_error is False
    assert r_big.metadata["truncated"] is True
    assert "Truncated" in r_big.content

    # Direct call still enforces FilesystemSandbox
    r_escape = await reader.execute({"path": "../../etc/passwd"})
    assert r_escape.is_error is True
    assert r_escape.metadata.get("sandbox_violation") is True

    w_escape = await writer.execute({"path": "../evil.txt", "content": "boom"})
    assert w_escape.is_error is True
    assert w_escape.metadata.get("sandbox_violation") is True


@pytest.mark.asyncio
async def test_write_file_sets_0644_for_new_and_preserves_existing_mode(tmp_path: Path) -> None:
    fs = FilesystemSandbox(tmp_path / "ws", max_file_bytes=4096)
    writer = WriteFileTool(fs)

    # New file must be 0o644 (not 0o600 from NamedTemporaryFile)
    res_new = await writer.execute({"path": "public.txt", "content": "hello"})
    assert res_new.is_error is False
    target = fs.workspace_root / "public.txt"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644

    # Existing file with custom permissions must preserve its mode across overwrite & append
    os.chmod(target, 0o640)
    res_overwrite = await writer.execute(
        {"path": "public.txt", "content": "updated", "mode": "overwrite"}
    )
    assert res_overwrite.is_error is False
    assert stat.S_IMODE(target.stat().st_mode) == 0o640

    res_append = await writer.execute(
        {"path": "public.txt", "content": "\nmore", "mode": "append"}
    )
    assert res_append.is_error is False
    assert stat.S_IMODE(target.stat().st_mode) == 0o640


# ---------------------------------------------------------------------------
# http_request tool tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_http_request_tool_uses_network_sandbox() -> None:
    async def _resolver(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    ns = NetworkSandbox(SandboxConfig(), resolver=_resolver)

    with respx.mock(assert_all_mocked=True) as mock_router:
        mock_router.get("https://api.example.com/info").mock(
            return_value=httpx.Response(
                200,
                text="hello world",
                headers={"Content-Type": "text/plain", "X-Ignored": "yes"},
            )
        )
        async with httpx.AsyncClient(follow_redirects=False) as client:
            tool = HTTPRequestTool(ns, max_response_bytes=1024, client=client)
            ok = await tool.execute({"method": "GET", "url": "https://api.example.com/info"})
            assert ok.is_error is False
            assert "HTTP 200" in ok.content
            assert "hello world" in ok.content
            assert "content-type: text/plain" in ok.content.lower()

            blocked = await tool.execute(
                {"method": "GET", "url": "http://169.254.169.254/latest/meta-data"}
            )
            assert blocked.is_error is True
            assert blocked.metadata.get("sandbox_violation") is True


# ---------------------------------------------------------------------------
# web_search backends & conditional registration tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_web_search_backends_tavily_brave_searxng() -> None:
    with respx.mock(assert_all_mocked=True) as mock_router:
        mock_router.post(TavilySearchBackend.ENDPOINT).mock(
            return_value=httpx.Response(
                200,
                json={
                    "results": [
                        {"title": "Tavily Hit", "url": "https://t.example.com", "content": "T snippet"}
                    ]
                },
            )
        )
        mock_router.get(BraveSearchBackend.ENDPOINT).mock(
            return_value=httpx.Response(
                200,
                json={
                    "web": {
                        "results": [
                            {
                                "title": "Brave Hit",
                                "url": "https://b.example.com",
                                "description": "B snippet",
                            }
                        ]
                    }
                },
            )
        )
        mock_router.get("http://searxng:8080/search").mock(
            return_value=httpx.Response(
                200,
                json={
                    "results": [
                        {"title": "SearXNG Hit", "url": "https://s.example.com", "content": "S snippet"}
                    ]
                },
            )
        )

        async with httpx.AsyncClient() as client:
            t_tool = WebSearchTool(TavilySearchBackend("tvly-key", client=client))
            t_res = await t_tool.execute({"query": "mini agent", "top_k": 3})
            assert t_res.is_error is False
            assert "Tavily Hit" in t_res.content

            b_tool = WebSearchTool(BraveSearchBackend("brave-key", client=client))
            b_res = await b_tool.execute({"query": "mini agent", "top_k": 3})
            assert b_res.is_error is False
            assert "Brave Hit" in b_res.content

            s_tool = WebSearchTool(SearXNGSearchBackend("http://searxng:8080", client=client))
            s_res = await s_tool.execute({"query": "mini agent", "top_k": 3})
            assert s_res.is_error is False
            assert "SearXNG Hit" in s_res.content


def test_builtin_registry_web_search_feature_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fs = FilesystemSandbox(tmp_path / "ws")
    ns = NetworkSandbox(SandboxConfig())

    # 1. Default (enabled=False): web_search MUST NOT be registered
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-real-key")
    cfg_disabled = AppConfig(tools=ToolsConfig(web_search=WebSearchConfig(enabled=False)))
    reg_disabled = build_default_registry(cfg_disabled, fs, ns)
    assert set(reg_disabled.list_names()) == {"read_file", "write_file", "http_request"}
    assert reg_disabled.get("web_search") is None

    # 2. enabled=True with Tavily but missing API key: MUST NOT be registered
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    cfg_no_key = AppConfig(
        tools=ToolsConfig(
            web_search=WebSearchConfig(enabled=True, provider="tavily", api_key_env="TAVILY_API_KEY")
        )
    )
    reg_no_key = build_default_registry(cfg_no_key, fs, ns)
    assert "web_search" not in reg_no_key

    # 3. enabled=True with Tavily AND API key set: MUST be registered
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test-key")
    reg_tavily = build_default_registry(cfg_no_key, fs, ns)
    assert "web_search" in reg_tavily

    # 4. enabled=True with Brave AND API key set: MUST be registered
    monkeypatch.setenv("BRAVE_API_KEY", "brave-test-key")
    cfg_brave = AppConfig(
        tools=ToolsConfig(
            web_search=WebSearchConfig(enabled=True, provider="brave", api_key_env="BRAVE_API_KEY")
        )
    )
    reg_brave = build_default_registry(cfg_brave, fs, ns)
    assert "web_search" in reg_brave

    # 5. enabled=True with SearXNG: registered iff searxng_url is non-empty
    cfg_searxng_ok = AppConfig(
        tools=ToolsConfig(
            web_search=WebSearchConfig(enabled=True, provider="searxng", searxng_url="http://searxng:8080")
        )
    )
    assert "web_search" in build_default_registry(cfg_searxng_ok, fs, ns)

    cfg_searxng_empty = AppConfig(
        tools=ToolsConfig(
            web_search=WebSearchConfig(enabled=True, provider="searxng", searxng_url="   ")
        )
    )
    assert "web_search" not in build_default_registry(cfg_searxng_empty, fs, ns)
