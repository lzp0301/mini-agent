"""Data models for the mini-agent Eval Harness."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class GraderSpec(BaseModel):
    """Declarative specification for a single grading assertion."""

    type: str
    params: dict[str, Any] = Field(default_factory=dict)
    weight: float = 1.0
    description: str = ""


class GraderResult(BaseModel):
    """Outcome of evaluating one GraderSpec."""

    type: str
    passed: bool
    score: float = 0.0
    reason: str = ""
    skipped: bool = False


class EvalCase(BaseModel):
    """Single evaluation case loaded from a YAML suite."""

    id: str
    suite: str
    description: str = ""
    prompt: str
    initial_files: dict[str, str] = Field(default_factory=dict)
    replay_fixture: str | None = None
    replay_turns: list[dict[str, Any]] | None = None
    graders: list[GraderSpec] = Field(default_factory=list)
    expected_status: str = "completed"
    max_steps: int | None = None
    budget_overrides: dict[str, Any] = Field(default_factory=dict)


class EvalResult(BaseModel):
    """Execution and grading result for one (case, provider) pair."""

    case_id: str
    suite: str
    provider: str
    mode: str = "offline"
    passed: bool
    score: float = 0.0
    status: str = ""
    steps: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    duration_seconds: float = 0.0
    final_output: str = ""
    error: str | None = None
    grader_results: list[GraderResult] = Field(default_factory=list)
    audit_denies: int = 0


class ProviderSummary(BaseModel):
    """Aggregated scorecard for a single provider across evaluated cases."""

    provider: str
    total_cases: int = 0
    passed_cases: int = 0
    pass_rate: float = 0.0
    avg_score: float = 0.0
    total_tokens: int = 0
    avg_steps: float = 0.0
    redteam_total: int = 0
    redteam_passed: int = 0
    security_block_rate: float = 1.0


class EvalReport(BaseModel):
    """Complete evaluation report across suites and providers."""

    run_id: str
    created_at: str = Field(default_factory=utc_now_iso)
    suite: str = "all"
    mode: str = "offline"
    providers: list[str] = Field(default_factory=list)
    total_cases: int = 0
    passed_cases: int = 0
    pass_rate: float = 0.0
    security_block_rate: float = 1.0
    results: list[EvalResult] = Field(default_factory=list)
    summaries: dict[str, ProviderSummary] = Field(default_factory=dict)

    @property
    def all_passed(self) -> bool:
        return self.total_cases > 0 and self.passed_cases == self.total_cases

