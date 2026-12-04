"""Filesystem sandbox confining all file access strictly within a workspace root."""

from __future__ import annotations

import errno
import os
from pathlib import Path

from mini_agent.sandbox.exceptions import FilesystemSandboxError


class FilesystemSandbox:
    """Enforces workspace jail for read and write operations.

    Defends against:
    - Relative path traversal (`../`)
    - Absolute paths outside workspace (e.g. `/etc/passwd`)
    - Prefix confusion (`/workspace_evil` vs `/workspace`)
    - Symlinks (on target file, dangling symlinks, or any parent directory) escaping workspace
    - Symlink loops and null-byte injection
    - Single-file write size exceeding `max_file_bytes`
    """

    def __init__(self, workspace_dir: str | Path, max_file_bytes: int = 1048576) -> None:
        if max_file_bytes <= 0:
            raise ValueError("max_file_bytes must be positive")
        ws_path = Path(workspace_dir)
        ws_path.mkdir(parents=True, exist_ok=True)
        self.workspace_root: Path = Path(os.path.realpath(ws_path))
        self.max_file_bytes: int = max_file_bytes

    def _is_within_workspace(self, real_path: Path) -> bool:
        return real_path == self.workspace_root or real_path.is_relative_to(self.workspace_root)

    def _validate_intermediate_symlinks(self, candidate: Path) -> None:
        """Walk existing path prefixes to ensure no intermediate symlink escapes workspace."""
        # Only walk if the lexical candidate starts inside workspace_root or via relative path.
        # Even for absolute paths outside workspace, final realpath check catches them.
        parts = candidate.parts
        if not parts:
            return
        current = Path(parts[0])
        for part in parts[1:]:
            if part in ("", "."):
                continue
            current = current / part
            try:
                is_link = current.is_symlink()
            except OSError as exc:
                raise FilesystemSandboxError(
                    f"Invalid path component {part!r}: {exc}",
                    details={"path": str(candidate)},
                ) from exc

            if is_link:
                # Detect symlink loop explicitly when target exists or loops
                try:
                    os.stat(current)
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise FilesystemSandboxError(
                            f"Symlink loop detected at {current}",
                            details={"path": str(candidate)},
                        ) from exc
                resolved_prefix = Path(os.path.realpath(current))
                if not self._is_within_workspace(resolved_prefix):
                    raise FilesystemSandboxError(
                        f"Symlink escape blocked: '{current}' points outside workspace",
                        details={"path": str(candidate), "resolved": str(resolved_prefix)},
                    )

    def _resolve_path(self, rel_or_abs_path: str | Path, *, operation: str) -> Path:
        if not isinstance(rel_or_abs_path, (str, Path)):
            raise FilesystemSandboxError(
                f"Invalid path type for {operation}: expected string or Path"
            )
        raw = str(rel_or_abs_path)
        if not raw or not raw.strip():
            raise FilesystemSandboxError(f"Empty path is not allowed for {operation}")
        if "\x00" in raw:
            raise FilesystemSandboxError(
                f"Null byte in path is not allowed for {operation}",
                details={"path": raw},
            )
        # Reject control characters (including \n, \r, \t) in path components.
        # Defense in depth: workspace entry names are embedded verbatim into the
        # system prompt (harness/prompt.py), so a newline in a filename would let
        # untrusted content inject new "## Instructions" sections into the prompt.
        if any(ch in raw for ch in ("\n", "\r", "\t")) or any(
            ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw
        ):
            raise FilesystemSandboxError(
                f"Control characters are not allowed in paths for {operation}",
                details={"path": raw.replace("\n", "\\n").replace("\r", "\\r")},
            )

        raw_path = Path(raw)
        if raw_path.is_absolute():
            candidate = raw_path
        else:
            candidate = self.workspace_root / raw_path

        # Check intermediate symlinks before collapsing via realpath
        self._validate_intermediate_symlinks(candidate)

        try:
            # Verify no symlink loop on the target itself
            if candidate.is_symlink():
                try:
                    os.stat(candidate)
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise FilesystemSandboxError(
                            f"Symlink loop detected for path '{raw}'",
                            details={"path": raw},
                        ) from exc
            real_target = Path(os.path.realpath(candidate))
        except FilesystemSandboxError:
            raise
        except (OSError, RuntimeError) as exc:
            raise FilesystemSandboxError(
                f"Failed to resolve path '{raw}': {exc}",
                details={"path": raw},
            ) from exc

        if not self._is_within_workspace(real_target):
            raise FilesystemSandboxError(
                f"Path escape blocked ({operation}): '{raw}' resolves outside workspace '{self.workspace_root}'",
                details={"path": raw, "resolved": str(real_target)},
            )

        if real_target == self.workspace_root:
            raise FilesystemSandboxError(
                f"Cannot {operation} workspace root directory directly",
                details={"path": raw},
            )

        return real_target

    def resolve_read(self, rel_or_abs_path: str | Path) -> Path:
        """Resolve and validate a path for reading inside the workspace."""
        return self._resolve_path(rel_or_abs_path, operation="read")

    def resolve_write(self, rel_or_abs_path: str | Path) -> Path:
        """Resolve and validate a path for writing inside the workspace."""
        return self._resolve_path(rel_or_abs_path, operation="write")

    def check_write_size(self, num_bytes: int) -> None:
        """Validate that a write payload does not exceed `max_file_bytes`."""
        if num_bytes < 0:
            raise FilesystemSandboxError("Write size cannot be negative")
        if num_bytes > self.max_file_bytes:
            raise FilesystemSandboxError(
                f"Write size {num_bytes} bytes exceeds sandbox limit of {self.max_file_bytes} bytes",
                details={"num_bytes": num_bytes, "max_file_bytes": self.max_file_bytes},
            )
