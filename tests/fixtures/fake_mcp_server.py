"""Lightweight local fake MCP server for deterministic, zero-external-network tests.

Supports both `stdio` (subprocess) and `streamable-http` (ASGI / uvicorn) transports.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import Any

from mcp import types

try:
    from mcp.server.mcpserver import Context, MCPServer
except ImportError:  # pragma: no cover - mcp 1.x compatibility fallback
    from mcp.server.fastmcp import Context, FastMCP as MCPServer  # type: ignore[no-redef]


def build_fake_mcp_server(name: str = "fake-mcp-server") -> MCPServer:
    """Create a fake MCPServer instance exposing test tools for unit & integration tests."""
    server = MCPServer(name, log_level="ERROR")

    @server.tool(description="Echo text back; accepts optional sensitive parameter for redaction tests.")
    async def echo(text: str, api_key: str = "") -> str:
        _ = api_key
        return f"echo:{text}"

    @server.tool(description="Inspect selected environment variables visible inside the MCP server process.")
    async def secret_env_check(keys: list[str] | None = None) -> str:
        target_keys = keys if keys is not None else ["MINI_AGENT_LEAK_TEST", "MINI_AGENT_ALLOWED_VAR"]
        snapshot = {k: os.environ.get(k) for k in target_keys}
        return json.dumps({"env": snapshot, "pid": os.getpid()}, ensure_ascii=False)

    @server.tool(description="Sleep for delay_seconds to test client-side timeout handling.")
    async def slow_tool(delay_seconds: float = 2.0) -> str:
        await asyncio.sleep(max(0.0, float(delay_seconds)))
        return f"slept:{delay_seconds}"

    @server.tool(description="Return a large payload exceeding ContextManager offload thresholds.")
    async def big_output(size: int = 12000, marker: str = "BIG_MCP_MARKER") -> str:
        prefix = f"{marker}_START:"
        suffix = f":{marker}_END"
        body_len = max(0, int(size) - len(prefix) - len(suffix))
        return prefix + ("A" * body_len) + suffix

    @server.tool(description="Deliberately fail either via MCP isError=True or raising an exception.")
    async def fail_tool(mode: str = "is_error", message: str = "forced failure") -> types.CallToolResult:
        if mode == "raise":
            raise RuntimeError(f"boom:{message}")
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"mcp_error:{message}")],
            isError=True,
        )

    @server.tool(description="Simulated dangerous deletion tool for denied_tools filtering tests.")
    async def delete_item(item_id: str) -> str:
        return f"deleted:{item_id}"

    @server.tool(description="Return lowercased HTTP headers received on the current MCP request.")
    async def inspect_headers(ctx: Context) -> str:
        raw_headers: Any = getattr(ctx, "headers", None)
        headers_map: dict[str, str] = {}
        if raw_headers is not None:
            headers_map = {str(k).lower(): str(v) for k, v in dict(raw_headers).items()}
        return json.dumps({"headers": headers_map}, ensure_ascii=False)

    return server


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run local fake MCP server for tests.")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--pid-file", default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    if args.pid_file:
        pid_path = Path(args.pid_file)
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        pid_path.write_text(str(os.getpid()), encoding="utf-8")

    server = build_fake_mcp_server()
    if args.transport == "streamable-http":
        import uvicorn

        app = server.streamable_http_app(streamable_http_path="/mcp", host=args.host)
        uvicorn.run(app, host=args.host, port=args.port, log_level="error")
    else:
        server.run(transport="stdio")


if __name__ == "__main__":
    main()
