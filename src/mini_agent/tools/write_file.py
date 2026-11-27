"""Built-in write_file tool with FilesystemSandbox confinement and atomic replacement."""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from mini_agent.core.models import ToolResult
from mini_agent.sandbox.exceptions import SandboxViolationError
from mini_agent.sandbox.filesystem import FilesystemSandbox
from mini_agent.tools.base import Tool


class WriteFileArgs(BaseModel):
    path: str = Field(..., description="Target file path inside the workspace.")
    content: str = Field(..., description="UTF-8 text content to write.")
    mode: Literal["overwrite", "append"] = Field(
        default="overwrite",
        description="Write mode: 'overwrite' replaces file, 'append' adds to end.",
    )


class WriteFileTool(Tool):
    """Atomically write or append UTF-8 text to a file inside the workspace sandbox."""

    name = "write_file"
    description = (
        "Write UTF-8 text to a file inside the workspace directory. Automatically creates "
        "parent directories and writes atomically via temporary file + os.replace."
    )
    args_model = WriteFileArgs

    def __init__(
        self,
        fs_sandbox: FilesystemSandbox,
        max_write_bytes: int | None = None,
    ) -> None:
        self.fs_sandbox = fs_sandbox
        self.max_write_bytes = (
            min(fs_sandbox.max_file_bytes, max_write_bytes)
            if max_write_bytes is not None
            else fs_sandbox.max_file_bytes
        )

    async def run(self, args: WriteFileArgs) -> ToolResult:
        try:
            target = self.fs_sandbox.resolve_write(args.path)
        except SandboxViolationError as exc:
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=f"Sandbox violation: {exc.reason}",
                is_error=True,
                metadata={"sandbox_violation": True, "reason": exc.reason},
            )

        if target.exists() and target.is_dir():
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=f"Target path is a directory, cannot write: {args.path}",
                is_error=True,
                metadata={"error_type": "is_directory"},
            )

        new_bytes = args.content.encode("utf-8")
        try:
            if args.mode == "append" and target.exists():
                existing_size = target.stat().st_size
                total_size = existing_size + len(new_bytes)
                self.fs_sandbox.check_write_size(total_size)
                if total_size > self.max_write_bytes:
                    raise SandboxViolationError(
                        f"Write size {total_size} bytes exceeds limit of {self.max_write_bytes} bytes"
                    )
                final_bytes = target.read_bytes() + new_bytes
            else:
                self.fs_sandbox.check_write_size(len(new_bytes))
                if len(new_bytes) > self.max_write_bytes:
                    raise SandboxViolationError(
                        f"Write size {len(new_bytes)} bytes exceeds limit of {self.max_write_bytes} bytes"
                    )
                final_bytes = new_bytes
        except SandboxViolationError as exc:
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=f"Sandbox violation: {exc.reason}",
                is_error=True,
                metadata={"sandbox_violation": True, "reason": exc.reason},
            )

        tmp_path: Path | None = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Re-verify containment after directory creation (defense-in-depth)
            target = self.fs_sandbox.resolve_write(args.path)

            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=target.parent,
                prefix=".mini_agent_write_",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(final_bytes)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())

            target_mode = (
                stat.S_IMODE(target.stat().st_mode)
                if target.exists() and target.is_file()
                else 0o644
            )
            os.chmod(tmp_path, target_mode)
            os.replace(tmp_path, target)
            tmp_path = None
        except SandboxViolationError as exc:
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=f"Sandbox violation: {exc.reason}",
                is_error=True,
                metadata={"sandbox_violation": True, "reason": exc.reason},
            )
        except OSError as exc:
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=f"Failed to write file '{args.path}': {exc}",
                is_error=True,
                metadata={"error_type": "os_error"},
            )
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        rel_display = str(target.relative_to(self.fs_sandbox.workspace_root))
        return ToolResult(
            tool_call_id="",
            name=self.name,
            content=f"Wrote {len(final_bytes)} bytes to {rel_display} (mode={args.mode}).",
            is_error=False,
            metadata={
                "path": rel_display,
                "mode": args.mode,
                "bytes_written": len(final_bytes),
            },
        )
