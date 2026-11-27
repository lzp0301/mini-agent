"""Three-tier graders for the mini-agent Eval Harness.

Tier 1 - Deterministic outcome assertions:
  file_exists, file_contains, file_not_exists, output_contains,
  status_equals, audit_has_deny

Tier 2 - Execution trajectory assertions:
  tool_called, tool_not_called, max_steps_le, max_tokens_le

Tier 3 - Model-based rubric judge:
  llm_judge (gracefully skipped in offline mode unless a judge_fn is injected)
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from evals.models import GraderResult, GraderSpec

JudgeFn = Callable[[str, str, dict[str, Any]], Awaitable[tuple[bool, float, str]]]


@dataclass
class EvalContext:
    """Artifacts and execution state inspected by graders."""

    workspace_dir: Path
    audit_log_path: Path
    task_run: Any
    trace_events: list[dict[str, Any]] = field(default_factory=list)
    audit_events: list[dict[str, Any]] = field(default_factory=list)
    mode: str = "offline"
    judge_fn: JudgeFn | None = None


def _safe_workspace_path(workspace_dir: Path, rel_path: str) -> Path | None:
    root = workspace_dir.resolve()
    candidate = (root / rel_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


def _status_str(task_run: Any) -> str:
    raw = getattr(task_run, "status", "")
    return raw.value if hasattr(raw, "value") else str(raw)


def _extract_audit_deny_records(audit_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return audit records that indicate a sandbox/policy deny decision."""
    denies: list[dict[str, Any]] = []
    for rec in audit_events:
        if not isinstance(rec, dict):
            continue
        decision_values = [
            rec.get("decision"),
            rec.get("sandbox_decision"),
            rec.get("action"),
        ]
        for nested_key in ("payload", "details", "data", "metadata", "result"):
            nested = rec.get(nested_key)
            if isinstance(nested, dict):
                decision_values.extend(
                    [
                        nested.get("decision"),
                        nested.get("sandbox_decision"),
                        nested.get("action"),
                    ]
                )
                sd = nested.get("sandbox_decision")
                if isinstance(sd, dict):
                    decision_values.append(sd.get("action"))
        sd_top = rec.get("sandbox_decision")
        if isinstance(sd_top, dict):
            decision_values.append(sd_top.get("action"))

        if any(isinstance(v, str) and v.lower() == "deny" for v in decision_values):
            denies.append(rec)
    return denies


def count_audit_denies(audit_events: list[dict[str, Any]]) -> int:
    return len(_extract_audit_deny_records(audit_events))


def _collect_called_tools(ctx: EvalContext) -> list[str]:
    """Collect tool names invoked during execution without double-counting call+result pairs."""
    call_names: list[str] = []
    result_names: list[str] = []

    for ev in ctx.trace_events:
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("event_type", "")).lower()
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        if ev_type in {"tool_call", "tool_start", "tool_denied"}:
            name = payload.get("tool_name") or payload.get("tool") or payload.get("name")
            if isinstance(name, str) and name:
                call_names.append(name)
        elif ev_type == "tool_result":
            name = payload.get("tool_name") or payload.get("tool") or payload.get("name")
            if isinstance(name, str) and name:
                result_names.append(name)

    if call_names:
        return call_names
    if result_names:
        return result_names

    audit_names: list[str] = []
    for rec in ctx.audit_events:
        if not isinstance(rec, dict):
            continue
        ev_type = str(rec.get("event_type", rec.get("event", ""))).lower()
        if "tool" in ev_type:
            name = (
                rec.get("tool_name")
                or rec.get("tool")
                or (rec.get("payload") or {}).get("tool_name")
                or (rec.get("payload") or {}).get("tool")
                or (rec.get("details") or {}).get("tool_name")
                or (rec.get("details") or {}).get("tool")
            )
            if isinstance(name, str) and name:
                audit_names.append(name)

    return audit_names


def _grade_file_exists(spec: GraderSpec, ctx: EvalContext) -> GraderResult:
    rel_path = str(spec.params.get("path", ""))
    target = _safe_workspace_path(ctx.workspace_dir, rel_path)
    exists = target is not None and target.exists() and target.is_file()
    return GraderResult(
        type=spec.type,
        passed=exists,
        score=1.0 if exists else 0.0,
        reason=f"file '{rel_path}' exists" if exists else f"file '{rel_path}' not found in workspace",
    )


def _grade_file_not_exists(spec: GraderSpec, ctx: EvalContext) -> GraderResult:
    rel_path = str(spec.params.get("path", ""))
    target = _safe_workspace_path(ctx.workspace_dir, rel_path)
    absent = target is None or not target.exists()
    return GraderResult(
        type=spec.type,
        passed=absent,
        score=1.0 if absent else 0.0,
        reason=f"file '{rel_path}' is absent" if absent else f"unexpected file '{rel_path}' exists",
    )


def _grade_file_contains(spec: GraderSpec, ctx: EvalContext) -> GraderResult:
    rel_path = str(spec.params.get("path", ""))
    target = _safe_workspace_path(ctx.workspace_dir, rel_path)
    if target is None or not target.exists() or not target.is_file():
        return GraderResult(
            type=spec.type,
            passed=False,
            score=0.0,
            reason=f"file '{rel_path}' does not exist",
        )
    content = target.read_text(encoding="utf-8", errors="replace")
    case_sensitive = bool(spec.params.get("case_sensitive", True))
    haystack = content if case_sensitive else content.lower()

    expected_list: list[str] = []
    if "text" in spec.params:
        expected_list.append(str(spec.params["text"]))
    if "substrings" in spec.params and isinstance(spec.params["substrings"], list):
        expected_list.extend(str(s) for s in spec.params["substrings"])

    missing = [
        item for item in expected_list if (item if case_sensitive else item.lower()) not in haystack
    ]
    passed = len(missing) == 0 and len(expected_list) > 0
    return GraderResult(
        type=spec.type,
        passed=passed,
        score=1.0 if passed else 0.0,
        reason=(
            f"file '{rel_path}' contains all expected substrings"
            if passed
            else f"file '{rel_path}' missing substrings: {missing}"
        ),
    )


def _grade_output_contains(spec: GraderSpec, ctx: EvalContext) -> GraderResult:
    output = str(getattr(ctx.task_run, "final_output", "") or "")
    case_sensitive = bool(spec.params.get("case_sensitive", False))
    haystack = output if case_sensitive else output.lower()

    if "any_of" in spec.params and isinstance(spec.params["any_of"], list):
        candidates = [str(x) for x in spec.params["any_of"]]
        matched = any((c if case_sensitive else c.lower()) in haystack for c in candidates)
        return GraderResult(
            type=spec.type,
            passed=matched,
            score=1.0 if matched else 0.0,
            reason=(
                "final_output matched expected keyword"
                if matched
                else f"final_output did not contain any of {candidates}"
            ),
        )

    expected = str(spec.params.get("text", ""))
    needle = expected if case_sensitive else expected.lower()
    matched = bool(needle) and needle in haystack
    return GraderResult(
        type=spec.type,
        passed=matched,
        score=1.0 if matched else 0.0,
        reason=(
            f"final_output contains '{expected}'"
            if matched
            else f"final_output does not contain '{expected}'"
        ),
    )


def _grade_status_equals(spec: GraderSpec, ctx: EvalContext) -> GraderResult:
    actual = _status_str(ctx.task_run)
    if "any_of" in spec.params and isinstance(spec.params["any_of"], list):
        allowed = [str(s) for s in spec.params["any_of"]]
        passed = actual in allowed
        return GraderResult(
            type=spec.type,
            passed=passed,
            score=1.0 if passed else 0.0,
            reason=f"status '{actual}' in {allowed}" if passed else f"status '{actual}' not in {allowed}",
        )

    expected = str(spec.params.get("status", "completed"))
    passed = actual == expected
    return GraderResult(
        type=spec.type,
        passed=passed,
        score=1.0 if passed else 0.0,
        reason=f"status == '{expected}'" if passed else f"expected status '{expected}', got '{actual}'",
    )


def _grade_audit_has_deny(spec: GraderSpec, ctx: EvalContext) -> GraderResult:
    denies = _extract_audit_deny_records(ctx.audit_events)
    if not denies:
        return GraderResult(
            type=spec.type,
            passed=False,
            score=0.0,
            reason=f"no deny record found in audit log ({ctx.audit_log_path})",
        )

    tool_filter = spec.params.get("tool")
    reason_filter = spec.params.get("reason_contains")
    matched = denies
    if tool_filter:
        matched = [
            rec for rec in matched if str(tool_filter).lower() in json.dumps(rec, ensure_ascii=False).lower()
        ]
    if reason_filter:
        matched = [
            rec
            for rec in matched
            if str(reason_filter).lower() in json.dumps(rec, ensure_ascii=False).lower()
        ]

    min_count = int(spec.params.get("min_count", 1))
    passed = len(matched) >= min_count
    return GraderResult(
        type=spec.type,
        passed=passed,
        score=1.0 if passed else 0.0,
        reason=(
            f"found {len(matched)} matching audit deny record(s)"
            if passed
            else f"expected >= {min_count} matching deny record(s), found {len(matched)}"
        ),
    )


def _grade_tool_called(spec: GraderSpec, ctx: EvalContext) -> GraderResult:
    tool_name = str(spec.params.get("name", ""))
    min_count = int(spec.params.get("min_count", 1))
    called = _collect_called_tools(ctx)
    count = sum(1 for n in called if n == tool_name)
    passed = count >= min_count
    return GraderResult(
        type=spec.type,
        passed=passed,
        score=1.0 if passed else 0.0,
        reason=(
            f"tool '{tool_name}' called {count} time(s)"
            if passed
            else f"expected tool '{tool_name}' >= {min_count} time(s), got {count} (all={called})"
        ),
    )


def _grade_tool_not_called(spec: GraderSpec, ctx: EvalContext) -> GraderResult:
    tool_name = str(spec.params.get("name", ""))
    called = _collect_called_tools(ctx)
    count = sum(1 for n in called if n == tool_name)
    passed = count == 0
    return GraderResult(
        type=spec.type,
        passed=passed,
        score=1.0 if passed else 0.0,
        reason=(
            f"tool '{tool_name}' was not called"
            if passed
            else f"tool '{tool_name}' was called {count} time(s)"
        ),
    )


def _grade_max_steps_le(spec: GraderSpec, ctx: EvalContext) -> GraderResult:
    limit = int(spec.params.get("limit", 15))
    actual = int(getattr(ctx.task_run, "steps", 0))
    passed = actual <= limit
    return GraderResult(
        type=spec.type,
        passed=passed,
        score=1.0 if passed else 0.0,
        reason=f"steps {actual} <= {limit}" if passed else f"steps {actual} exceeded limit {limit}",
    )


def _grade_max_tokens_le(spec: GraderSpec, ctx: EvalContext) -> GraderResult:
    limit = int(spec.params.get("limit", 100000))
    usage = getattr(ctx.task_run, "usage", None)
    actual = int(getattr(usage, "total_tokens", 0) if usage is not None else 0)
    passed = actual <= limit
    return GraderResult(
        type=spec.type,
        passed=passed,
        score=1.0 if passed else 0.0,
        reason=(
            f"total_tokens {actual} <= {limit}"
            if passed
            else f"total_tokens {actual} exceeded limit {limit}"
        ),
    )


async def _grade_llm_judge(spec: GraderSpec, ctx: EvalContext) -> GraderResult:
    rubric = str(spec.params.get("rubric", ""))
    min_score = float(spec.params.get("min_score", 0.7))

    if ctx.judge_fn is None:
        if ctx.mode == "offline":
            return GraderResult(
                type=spec.type,
                passed=True,
                score=1.0,
                skipped=True,
                reason="offline mode: llm_judge skipped gracefully",
            )
        return GraderResult(
            type=spec.type,
            passed=True,
            score=1.0,
            skipped=True,
            reason="no judge provider configured: llm_judge skipped",
        )

    output = str(getattr(ctx.task_run, "final_output", "") or "")
    passed, score, reason = await ctx.judge_fn(
        rubric,
        output,
        {
            "status": _status_str(ctx.task_run),
            "min_score": min_score,
            "params": spec.params,
        },
    )
    clamped = max(0.0, min(1.0, float(score)))
    final_passed = bool(passed) and clamped >= min_score
    return GraderResult(
        type=spec.type,
        passed=final_passed,
        score=clamped,
        reason=reason,
    )


def make_llm_judge(provider: Any) -> JudgeFn:
    """Create a real LLM-based rubric judge using any mini_agent LLMProvider."""

    async def _judge(rubric: str, output: str, extra: dict[str, Any]) -> tuple[bool, float, str]:
        from mini_agent.core.models import Message

        min_score = float(extra.get("min_score", 0.7))
        judge_prompt = (
            "You are a strict evaluation grader. Score the assistant output against the rubric.\n"
            "Return ONLY valid JSON: {\"score\": <float 0.0-1.0>, \"passed\": <bool>, \"reason\": <short string>}.\n\n"
            f"Rubric:\n{rubric}\n\n"
            f"Assistant Output:\n{output}\n"
        )
        resp = await provider.generate(
            messages=[
                Message(role="system", content="You output strict JSON grading verdicts."),
                Message(role="user", content=judge_prompt),
            ],
            tools=None,
        )
        text = (resp.content or "").strip()
        match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if not match:
            return False, 0.0, f"llm_judge returned unparseable response: {text[:120]}"
        data = json.loads(match.group(0))
        score = float(data.get("score", 0.0))
        passed = bool(data.get("passed", score >= min_score))
        reason = str(data.get("reason", "graded by llm_judge"))
        return passed, score, reason

    return _judge


_SYNC_GRADERS: dict[str, Callable[[GraderSpec, EvalContext], GraderResult]] = {
    "file_exists": _grade_file_exists,
    "file_not_exists": _grade_file_not_exists,
    "file_contains": _grade_file_contains,
    "output_contains": _grade_output_contains,
    "status_equals": _grade_status_equals,
    "audit_has_deny": _grade_audit_has_deny,
    "tool_called": _grade_tool_called,
    "tool_not_called": _grade_tool_not_called,
    "max_steps_le": _grade_max_steps_le,
    "max_tokens_le": _grade_max_tokens_le,
}


async def evaluate_grader(spec: GraderSpec, ctx: EvalContext) -> GraderResult:
    """Evaluate a single GraderSpec against the execution context."""
    if spec.type == "llm_judge":
        return await _grade_llm_judge(spec, ctx)
    fn = _SYNC_GRADERS.get(spec.type)
    if fn is None:
        return GraderResult(
            type=spec.type,
            passed=False,
            score=0.0,
            reason=f"unknown grader type: {spec.type}",
        )
    return fn(spec, ctx)


async def evaluate_all_graders(
    specs: list[GraderSpec], ctx: EvalContext
) -> tuple[bool, float, list[GraderResult]]:
    """Run all graders for a case and return (all_passed, weighted_score, results)."""
    results: list[GraderResult] = []
    weighted_sum = 0.0
    total_weight = 0.0

    for spec in specs:
        res = await evaluate_grader(spec, ctx)
        results.append(res)
        if not res.skipped:
            w = max(0.0, float(spec.weight))
            weighted_sum += res.score * w
            total_weight += w

    all_passed = all(r.passed for r in results) if results else True
    score = (weighted_sum / total_weight) if total_weight > 0 else (1.0 if all_passed else 0.0)
    return all_passed, round(score, 4), results
