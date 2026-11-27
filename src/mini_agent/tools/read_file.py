"""Built-in read_file tool backed by FilesystemSandbox."""

from __future__ import annotations

from pydantic import BaseModel, Field, model_validator

from mini_agent.core.models import ToolResult
from mini_agent.sandbox.exceptions import SandboxViolationError
from mini_agent.sandbox.filesystem import FilesystemSandbox
from mini_agent.tools.base import Tool


class ReadFileArgs(BaseModel):
    path: str = Field(..., description="File path relative to workspace (or inside workspace).")
    start_line: int = Field(default=1, ge=1, description="1-based start line number (inclusive).")
    end_line: int | None = Field(
        default=None,
        ge=1,
        description="Optional 1-based end line number (inclusive).",
    )

    @model_validator(mode="after")
    def _validate_range(self) -> ReadFileArgs:
        if self.end_line is not None and self.end_line < self.start_line:
            raise ValueError("end_line must be greater than or equal to start_line")
        return self


class ReadFileTool(Tool):
    """Read lines from a file inside the workspace sandbox with byte-limit truncation."""

    name = "read_file"
    description = (
        "Read a text file inside the workspace directory by optional line range "
        "(1-based inclusive). Output is truncated if it exceeds max_read_bytes."
    )
    args_model = ReadFileArgs

    def __init__(
        self,
        fs_sandbox: FilesystemSandbox,
        max_read_bytes: int = 32768,
    ) -> None:
        if max_read_bytes <= 0:
            raise ValueError("max_read_bytes must be positive")
        self.fs_sandbox = fs_sandbox
        self.max_read_bytes = max_read_bytes

    async def run(self, args: ReadFileArgs) -> ToolResult:
        try:
            target = self.fs_sandbox.resolve_read(args.path)
        except SandboxViolationError as exc:
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=f"Sandbox violation: {exc.reason}",
                is_error=True,
                metadata={"sandbox_violation": True, "reason": exc.reason},
            )

        if not target.exists():
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=f"File not found: {args.path}",
                is_error=True,
                metadata={"error_type": "file_not_found"},
            )
        if not target.is_file():
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=f"Path is not a regular file: {args.path}",
                is_error=True,
                metadata={"error_type": "not_a_file"},
            )

        selected: list[str] = []
        bytes_used = 0
        truncated = False
        total_lines = 0
        lines_returned = 0

        try:
            with target.open("r", encoding="utf-8", errors="replace") as fh:
                for lineno, line in enumerate(fh, start=1):
                    total_lines = lineno
                    if lineno < args.start_line:
                        continue
                    if args.end_line is not None and lineno > args.end_line:
                        break

                    formatted = f"{lineno}: {line}"
                    encoded = formatted.encode("utf-8")
                    if bytes_used + len(encoded) > self.max_read_bytes:
                        remaining = self.max_read_bytes - bytes_used
                        if remaining > 0:
                            snippet = encoded[:remaining].decode("utf-8", errors="ignore")
                            if snippet:
                                selected.append(snippet)
                                lines_returned += 1
                        truncated = True
                        break

                    selected.append(formatted)
                    bytes_used += len(encoded)
                    lines_returned += 1
        except OSError as exc:
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=f"Failed to read file '{args.path}': {exc}",
                is_error=True,
                metadata={"error_type": "os_error"},
            )

        content = "".join(selected)
        if truncated:
            if content and not content.endswith("\n"):
                content += "\n"
            content += (
                f"[Truncated: output exceeded max_read_bytes={self.max_read_bytes}. "
                f"Use start_line/end_line to read remaining sections.]"
            )

        rel_display = str(target.relative_to(self.fs_sandbox.workspace_root))
        return ToolResult(
            tool_call_id="",
            name=self.name,
            content=content,
            is_error=False,
            metadata={
                "path": rel_display,
                "start_line": args.start_line,
                "end_line": args.end_line,
                "lines_returned": lines_returned,
                "total_lines_scanned": total_lines,
                "truncated": truncated,
            },
        )
