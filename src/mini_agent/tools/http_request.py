"""Built-in http_request tool backed by NetworkSandbox.safe_request."""

from __future__ import annotations

import httpx
from pydantic import BaseModel, Field

from mini_agent.core.models import ToolResult
from mini_agent.sandbox.exceptions import SandboxViolationError
from mini_agent.sandbox.network import NetworkSandbox
from mini_agent.tools.base import Tool

_KEY_RESPONSE_HEADERS = (
    "content-type",
    "content-length",
    "location",
    "etag",
    "cache-control",
    "date",
    "last-modified",
)


class HTTPRequestArgs(BaseModel):
    method: str = Field(default="GET", description="HTTP method (subject to sandbox policy).")
    url: str = Field(..., description="Target http:// or https:// URL.")
    headers: dict[str, str] | None = Field(default=None, description="Optional HTTP request headers.")
    body: str | None = Field(default=None, description="Optional UTF-8 request body.")


class HTTPRequestTool(Tool):
    """Execute SSRF-protected outbound HTTP/HTTPS requests."""

    name = "http_request"
    description = (
        "Send an HTTP or HTTPS request through the network sandbox. "
        "Private/loopback/link-local IPs and unsafe redirects are blocked."
    )
    args_model = HTTPRequestArgs

    def __init__(
        self,
        net_sandbox: NetworkSandbox,
        timeout_seconds: float = 10.0,
        max_response_bytes: int = 262144,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.net_sandbox = net_sandbox
        self.timeout_seconds = timeout_seconds
        self.max_response_bytes = max_response_bytes
        self.client = client

    async def run(self, args: HTTPRequestArgs) -> ToolResult:
        try:
            resp = await self.net_sandbox.safe_request(
                method=args.method,
                url=args.url,
                headers=args.headers,
                body=args.body,
                timeout=self.timeout_seconds,
                max_bytes=self.max_response_bytes,
                client=self.client,
            )
        except SandboxViolationError as exc:
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=f"Sandbox violation: {exc.reason}",
                is_error=True,
                metadata={"sandbox_violation": True, "reason": exc.reason},
            )
        except httpx.HTTPError as exc:
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=f"HTTP request failed: {exc}",
                is_error=True,
                metadata={"error_type": type(exc).__name__},
            )

        selected_headers: dict[str, str] = {}
        lower_map = {k.lower(): (k, v) for k, v in resp.headers.items()}
        for key in _KEY_RESPONSE_HEADERS:
            if key in lower_map:
                orig_k, val = lower_map[key]
                selected_headers[orig_k] = val

        lines = [
            f"HTTP {resp.status_code}",
            f"URL: {resp.url}",
        ]
        if selected_headers:
            lines.append("Headers:")
            for k, v in selected_headers.items():
                lines.append(f"  {k}: {v}")
        lines.append("")
        lines.append(resp.text)
        if resp.truncated:
            lines.append(
                f"\n[Truncated: response body exceeded max_response_bytes={self.max_response_bytes}]"
            )

        return ToolResult(
            tool_call_id="",
            name=self.name,
            content="\n".join(lines),
            is_error=False,
            metadata={
                "status_code": resp.status_code,
                "url": resp.url,
                "headers": selected_headers,
                "truncated": resp.truncated,
                "redirects": resp.redirects,
            },
        )
