"""Runtime guardrails: 4D budget enforcement and doom-loop detection."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Literal

from pydantic import BaseModel

from mini_agent.config import BudgetConfig
from mini_agent.core.models import ToolCall, ToolResult, Usage


class BudgetCheckResult(BaseModel):
    ok: bool = True
    dimension: str | None = None
    reason: str = ""


class DoomLoopResult(BaseModel):
    triggered: bool = False
    action: Literal["none", "warn", "abort"] = "none"
    reason: str = ""
    injection_message: str = ""


class BudgetGuard:
    """Enforces 4-dimensional runtime budgets: steps, wall time, tokens, and USD cost."""

    def __init__(self, config: BudgetConfig) -> None:
        self.config = config
        self._start_time = time.monotonic()

    def reset(self) -> None:
        self._start_time = time.monotonic()

    def elapsed_seconds(self) -> float:
        return time.monotonic() - self._start_time

    def check(
        self,
        *,
        steps: int,
        usage: Usage,
        elapsed_seconds: float | None = None,
    ) -> BudgetCheckResult:
        if steps > self.config.max_steps:
            return BudgetCheckResult(
                ok=False,
                dimension="steps",
                reason=(
                    f"Step budget exceeded: step {steps} > max_steps {self.config.max_steps}"
                ),
            )

        elapsed = self.elapsed_seconds() if elapsed_seconds is None else elapsed_seconds
        if elapsed > self.config.max_wall_seconds:
            return BudgetCheckResult(
                ok=False,
                dimension="wall_time",
                reason=(
                    f"Wall-time budget exceeded: {elapsed:.2f}s > "
                    f"max_wall_seconds {self.config.max_wall_seconds}s"
                ),
            )

        if usage.total_tokens > self.config.max_total_tokens:
            return BudgetCheckResult(
                ok=False,
                dimension="tokens",
                reason=(
                    f"Token budget exceeded: {usage.total_tokens} > "
                    f"max_total_tokens {self.config.max_total_tokens}"
                ),
            )

        if usage.estimated_cost_usd > self.config.max_cost_usd:
            return BudgetCheckResult(
                ok=False,
                dimension="cost",
                reason=(
                    f"Cost budget exceeded: ${usage.estimated_cost_usd:.6f} > "
                    f"max_cost_usd ${self.config.max_cost_usd:.6f}"
                ),
            )

        return BudgetCheckResult(ok=True)


class DoomLoopDetector:
    """Detects repeated identical tool calls or consecutive tool errors.

    On first trigger (>= threshold), emits a corrective warning message so the
    model can break out of the loop. If the loop continues after warning, emits
    an `abort` action to circuit-break the run safely.
    """

    def __init__(self, threshold: int = 3, max_warnings: int = 1) -> None:
        self.threshold = max(2, threshold)
        self.max_warnings = max(0, max_warnings)
        self._last_fingerprint: str | None = None
        self._repeat_count: int = 0
        self._consecutive_errors: int = 0
        self._warnings_issued: int = 0

    @staticmethod
    def fingerprint(tool_call: ToolCall) -> str:
        canonical_args = json.dumps(
            tool_call.arguments, sort_keys=True, ensure_ascii=False, default=str
        )
        raw = f"{tool_call.name}:{canonical_args}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def record(
        self, tool_call: ToolCall, result: ToolResult | None = None
    ) -> DoomLoopResult:
        fp = self.fingerprint(tool_call)
        if fp == self._last_fingerprint:
            self._repeat_count += 1
        else:
            self._last_fingerprint = fp
            self._repeat_count = 1

        if result is not None and result.is_error:
            self._consecutive_errors += 1
        elif result is not None:
            self._consecutive_errors = 0

        reason = ""
        if self._repeat_count >= self.threshold:
            reason = (
                f"Doom loop detected: tool '{tool_call.name}' called "
                f"{self._repeat_count} consecutive times with identical arguments."
            )
        elif self._consecutive_errors >= self.threshold:
            reason = (
                f"Doom loop detected: {self._consecutive_errors} consecutive "
                f"tool errors (latest: '{tool_call.name}')."
            )

        if not reason:
            return DoomLoopResult(triggered=False, action="none")

        if self._warnings_issued < self.max_warnings:
            self._warnings_issued += 1
            return DoomLoopResult(
                triggered=True,
                action="warn",
                reason=reason,
                injection_message=(
                    f"[System Guardrail Warning] {reason} "
                    "Do NOT repeat the exact same failing call. Either change your "
                    "approach/arguments or conclude and explain the issue clearly to the user."
                ),
            )

        return DoomLoopResult(
            triggered=True,
            action="abort",
            reason=f"{reason} Circuit breaker tripped after prior warning.",
        )


__all__ = [
    "BudgetCheckResult",
    "BudgetGuard",
    "DoomLoopDetector",
    "DoomLoopResult",
]
