"""Harness hook enforcing filesystem and network sandbox checks before tool execution."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mini_agent.harness.hooks import HarnessHook, HookContext, HookDecision
from mini_agent.sandbox.exceptions import SandboxViolationError
from mini_agent.sandbox.filesystem import FilesystemSandbox
from mini_agent.sandbox.network import NetworkSandbox

if TYPE_CHECKING:
    from mini_agent.config import SandboxConfig


class SandboxHook(HarnessHook):
    """High-priority (priority=10) security checkpoint running before every tool call."""

    priority: int = 10

    def __init__(
        self,
        fs_sandbox: FilesystemSandbox,
        net_sandbox: NetworkSandbox,
        config: SandboxConfig,
    ) -> None:
        self.fs_sandbox = fs_sandbox
        self.net_sandbox = net_sandbox
        self.config = config

    async def before_tool(self, ctx: HookContext) -> HookDecision:
        if ctx.tool_call is None:
            return HookDecision(action="allow")

        tool_name = ctx.tool_call.name
        args = ctx.tool_call.arguments or {}

        try:
            if tool_name == "read_file":
                path = args.get("path")
                if not isinstance(path, str) or not path.strip():
                    return HookDecision(
                        action="deny",
                        reason="read_file requires a non-empty string 'path'",
                    )
                self.fs_sandbox.resolve_read(path)

            elif tool_name == "write_file":
                path = args.get("path")
                if not isinstance(path, str) or not path.strip():
                    return HookDecision(
                        action="deny",
                        reason="write_file requires a non-empty string 'path'",
                    )
                target = self.fs_sandbox.resolve_write(path)
                content = args.get("content", "")
                mode = args.get("mode", "overwrite")
                if isinstance(content, str):
                    new_bytes = len(content.encode("utf-8"))
                    if mode == "append" and target.exists() and target.is_file():
                        existing_bytes = target.stat().st_size
                        self.fs_sandbox.check_write_size(existing_bytes + new_bytes)
                    else:
                        self.fs_sandbox.check_write_size(new_bytes)

            elif tool_name == "http_request":
                method = args.get("method", "GET")
                url = args.get("url")
                if not isinstance(url, str) or not url.strip():
                    return HookDecision(
                        action="deny",
                        reason="http_request requires a non-empty string 'url'",
                    )
                self.net_sandbox.validate_method(str(method))
                await self.net_sandbox.validate_url(url)

        except SandboxViolationError as exc:
            return HookDecision(action="deny", reason=exc.reason)

        return HookDecision(action="allow")
