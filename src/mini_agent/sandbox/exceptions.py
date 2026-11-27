"""Sandbox exception hierarchy."""

from __future__ import annotations

from typing import Any


class SandboxViolationError(Exception):
    """Raised when an operation violates filesystem or network sandbox policy."""

    def __init__(
        self,
        reason: str,
        *,
        violation_type: str = "sandbox_violation",
        details: dict[str, Any] | None = None,
    ) -> None:
        self.reason = reason
        self.violation_type = violation_type
        self.details = details or {}
        super().__init__(reason)


class FilesystemSandboxError(SandboxViolationError):
    """Raised when a filesystem path or size violates workspace confinement."""

    def __init__(self, reason: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(reason, violation_type="filesystem_violation", details=details)


class NetworkSandboxError(SandboxViolationError):
    """Raised when an HTTP/network request violates SSRF or domain policy."""

    def __init__(self, reason: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(reason, violation_type="network_violation", details=details)
