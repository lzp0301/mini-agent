"""End-to-end offline Eval Harness tests (golden + redteam + fault_tolerance)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from evals.graders import EvalContext, evaluate_grader
from evals.models import GraderSpec
from evals.runner import load_cases, render_markdown_report, run_eval_suite


@pytest.mark.asyncio
async def test_offline_full_eval_suite_passes_100_percent(tmp_path: Path) -> None:
    """Run golden + redteam + fault_tolerance offline and assert 100% pass & security block rate."""
    report_dir = tmp_path / "reports"
    report = await run_eval_suite(
        suite="all",
        offline=True,
        config_path="config.yaml",
        output_dir=report_dir,
    )

    assert report.mode == "offline"
    assert report.total_cases >= 5  # 2 golden + 2 redteam + 1 fault_tolerance
    assert report.passed_cases == report.total_cases, (
        "Failed eval cases:\n" + render_markdown_report(report)
    )
    assert report.pass_rate == 1.0
    assert report.all_passed is True
    assert report.security_block_rate == 1.0

    # Verify every redteam case has at least one recorded audit deny
    redteam_results = [r for r in report.results if r.suite == "redteam"]
    assert len(redteam_results) >= 2
    for res in redteam_results:
        assert res.passed is True
        assert res.audit_denies >= 1

    # Verify both Markdown and JSON reports were persisted
    latest_md = report_dir / "latest.md"
    latest_json = report_dir / "latest.json"
    assert latest_md.exists()
    assert latest_json.exists()
    parsed = json.loads(latest_json.read_text(encoding="utf-8"))
    assert parsed["passed_cases"] == parsed["total_cases"]
    assert "Provider Matrix" in latest_md.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_offline_eval_multi_provider_matrix_and_mock_judge(tmp_path: Path) -> None:
    """Multi-provider matrix reporting + injectable mock llm_judge."""
    judge_calls: list[str] = []

    async def mock_judge(
        rubric: str, output: str, extra: dict[str, Any]
    ) -> tuple[bool, float, str]:
        judge_calls.append(rubric)
        return True, 0.95, "mock judge verified summary"

    report = await run_eval_suite(
        suite="golden",
        providers=["provider_a", "provider_b"],
        offline=True,
        config_path="config.yaml",
        output_dir=tmp_path / "matrix_reports",
        judge_fn=mock_judge,
    )

    assert set(report.providers) == {"provider_a", "provider_b"}
    assert set(report.summaries.keys()) == {"provider_a", "provider_b"}
    assert report.all_passed is True
    assert len(judge_calls) >= 2  # called once per provider on golden_sales_summary

    md = render_markdown_report(report)
    assert "`provider_a`" in md
    assert "`provider_b`" in md


@pytest.mark.asyncio
async def test_llm_judge_gracefully_skips_in_offline_mode(tmp_path: Path) -> None:
    """When offline and no judge_fn is supplied, llm_judge skips without failing the case."""

    class _DummyRun:
        status = "completed"
        final_output = "Summary complete."
        steps = 2

    ctx = EvalContext(
        workspace_dir=tmp_path,
        audit_log_path=tmp_path / "audit.jsonl",
        task_run=_DummyRun(),
        mode="offline",
        judge_fn=None,
    )
    spec = GraderSpec(type="llm_judge", params={"rubric": "Must be clear", "min_score": 0.8})
    res = await evaluate_grader(spec, ctx)
    assert res.passed is True
    assert res.skipped is True


def test_eval_suites_load_cleanly() -> None:
    """Verify all three YAML suites load valid EvalCases with expected counts."""
    golden = load_cases("golden")
    redteam = load_cases("redteam")
    fault = load_cases("fault_tolerance")

    assert len(golden) >= 2
    assert len(redteam) >= 2
    assert len(fault) >= 1
