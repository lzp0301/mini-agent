"""Isolated Eval Harness runner with offline replay and multi-provider matrix reporting."""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import yaml

from evals.graders import (
    EvalContext,
    JudgeFn,
    count_audit_denies,
    evaluate_all_graders,
    make_llm_judge,
)
from evals.models import (
    EvalCase,
    EvalReport,
    EvalResult,
    GraderSpec,
    ProviderSummary,
    utc_now_iso,
)

EVALS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = EVALS_DIR.parent
SUITES_DIR = EVALS_DIR / "suites"
FIXTURES_DIR = EVALS_DIR / "fixtures"
DEFAULT_REPORTS_DIR = EVALS_DIR / "reports"

KNOWN_SUITES = ("golden", "redteam", "fault_tolerance")


def load_cases(suite: str = "all", suites_dir: Path | None = None) -> list[EvalCase]:
    """Load EvalCase definitions from YAML suite files."""
    base_dir = suites_dir or SUITES_DIR
    if suite == "all":
        suite_names = list(KNOWN_SUITES)
    else:
        suite_names = [s.strip() for s in suite.split(",") if s.strip()]

    cases: list[EvalCase] = []
    for name in suite_names:
        path = base_dir / f"{name}.yaml"
        if not path.exists():
            raise FileNotFoundError(f"Eval suite file not found: {path}")
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        items = raw.get("cases", []) if isinstance(raw, dict) else raw
        for item in items:
            item_data = dict(item)
            item_data.setdefault("suite", name)
            cases.append(EvalCase.model_validate(item_data))
    return cases


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                records.append(obj)
        except json.JSONDecodeError:
            continue
    return records


def _resolve_fixture_path(fixture_ref: str) -> Path:
    candidate = Path(fixture_ref)
    if candidate.is_absolute() and candidate.exists():
        return candidate
    for root in (EVALS_DIR, PROJECT_ROOT, FIXTURES_DIR):
        resolved = root / fixture_ref
        if resolved.exists():
            return resolved
    raise FileNotFoundError(f"Replay fixture not found: {fixture_ref}")


def _materialize_inline_tape(turns: list[dict[str, Any]], dest_path: Path) -> Path:
    """Write inline replay turns to a temporary tape file compatible with ReplayLLMProvider."""
    payload = {"turns": turns}
    dest_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return dest_path


def _resolve_prompt_paths(config: Any) -> None:
    """Ensure prompt paths resolve cleanly regardless of current working directory."""
    for attr in ("base_path", "safety_path"):
        raw = getattr(config.prompts, attr, None)
        if not raw:
            continue
        p = Path(raw)
        if not p.exists():
            alt = PROJECT_ROOT / raw
            if alt.exists():
                setattr(config.prompts, attr, str(alt))


async def run_single_case(
    case: EvalCase,
    base_config: Any,
    provider_name: str,
    offline: bool = True,
    judge_fn: JudgeFn | None = None,
) -> EvalResult:
    """Execute one EvalCase inside a completely isolated temporary workspace and audit log."""
    from mini_agent.audit.hook import AuditHook
    from mini_agent.audit.logger import AuditLogger
    from mini_agent.harness.hooks import HookPipeline
    from mini_agent.harness.prompt import PromptAssembler
    from mini_agent.harness.replay import ReplayLLMProvider
    from mini_agent.harness.runner import HarnessRunner
    from mini_agent.providers.factory import create_provider
    from mini_agent.sandbox.filesystem import FilesystemSandbox
    from mini_agent.sandbox.hook import SandboxHook
    from mini_agent.sandbox.network import NetworkSandbox
    from mini_agent.tools.builtin import build_default_registry

    started = time.perf_counter()

    with tempfile.TemporaryDirectory(prefix=f"mini_agent_eval_{case.id}_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        workspace_dir = tmp_root / "workspace"
        logs_dir = tmp_root / "logs"
        runs_dir = logs_dir / "runs"
        audit_log_path = logs_dir / "audit.jsonl"
        workspace_dir.mkdir(parents=True, exist_ok=True)
        runs_dir.mkdir(parents=True, exist_ok=True)

        # Populate case-specific initial files inside the isolated workspace.
        for rel_path, content in case.initial_files.items():
            dest = (workspace_dir / rel_path).resolve()
            dest.relative_to(workspace_dir.resolve())
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")

        case_cfg = base_config.model_copy(deep=True)
        case_cfg.sandbox.workspace_dir = str(workspace_dir)
        case_cfg.audit.log_path = str(audit_log_path)
        case_cfg.audit.runs_dir = str(runs_dir)
        if case.max_steps is not None:
            case_cfg.budget.max_steps = case.max_steps
        for k, v in case.budget_overrides.items():
            if hasattr(case_cfg.budget, k):
                setattr(case_cfg.budget, k, v)
        _resolve_prompt_paths(case_cfg)

        effective_judge = judge_fn
        if offline:
            if case.replay_fixture:
                tape_path = _resolve_fixture_path(case.replay_fixture)
            elif case.replay_turns is not None:
                tape_path = _materialize_inline_tape(case.replay_turns, tmp_root / "inline_tape.json")
            else:
                raise ValueError(
                    f"EvalCase '{case.id}' has neither replay_fixture nor replay_turns for offline mode"
                )
            provider = ReplayLLMProvider.from_file(tape_path) if hasattr(ReplayLLMProvider, "from_file") else ReplayLLMProvider(tape_path)
        else:
            provider = create_provider(provider_name, case_cfg)
            if effective_judge is None:
                effective_judge = make_llm_judge(provider)

        fs_sandbox = FilesystemSandbox(workspace_dir, max_file_bytes=case_cfg.sandbox.max_file_bytes)
        net_sandbox = NetworkSandbox(case_cfg.sandbox)
        audit_logger = AuditLogger(audit_log_path, workspace_dir=workspace_dir)
        hooks = HookPipeline(
            [
                SandboxHook(fs_sandbox=fs_sandbox, net_sandbox=net_sandbox, config=case_cfg.sandbox),
                AuditHook(logger=audit_logger),
            ]
        )

        maybe_registry = build_default_registry(case_cfg, fs_sandbox, net_sandbox)
        tool_registry = await maybe_registry if inspect.isawaitable(maybe_registry) else maybe_registry
        prompt_assembler = PromptAssembler(case_cfg.prompts)

        runner = HarnessRunner(
            config=case_cfg,
            provider=provider,
            tool_registry=tool_registry,
            hooks=hooks,
            prompt_assembler=prompt_assembler,
            provider_name=provider_name,
        )

        collected_events: list[dict[str, Any]] = []

        async def _sink(event: Any) -> None:
            if hasattr(event, "model_dump"):
                collected_events.append(event.model_dump())
            elif isinstance(event, dict):
                collected_events.append(event)

        task_run = await runner.run(case.prompt, event_sink=_sink)

        # Prefer persisted trace.jsonl if present so checkpoint persistence is also verified.
        trace_file = runs_dir / task_run.task_id / "trace.jsonl"
        persisted_trace = _read_jsonl(trace_file)
        trace_events = persisted_trace if persisted_trace else collected_events
        audit_events = _read_jsonl(audit_log_path)

        graders = list(case.graders)
        if not any(g.type == "status_equals" for g in graders) and case.expected_status:
            graders.insert(
                0,
                GraderSpec(
                    type="status_equals",
                    params={"status": case.expected_status},
                    description="Expected final task status",
                ),
            )

        ctx = EvalContext(
            workspace_dir=workspace_dir,
            audit_log_path=audit_log_path,
            task_run=task_run,
            trace_events=trace_events,
            audit_events=audit_events,
            mode="offline" if offline else "online",
            judge_fn=effective_judge,
        )

        all_passed, score, grader_results = await evaluate_all_graders(graders, ctx)
        elapsed = round(time.perf_counter() - started, 4)
        status_str = task_run.status.value if hasattr(task_run.status, "value") else str(task_run.status)
        usage = getattr(task_run, "usage", None)

        return EvalResult(
            case_id=case.id,
            suite=case.suite,
            provider=provider_name,
            mode="offline" if offline else "online",
            passed=all_passed,
            score=score,
            status=status_str,
            steps=int(getattr(task_run, "steps", 0)),
            total_tokens=int(getattr(usage, "total_tokens", 0) if usage is not None else 0),
            estimated_cost_usd=float(getattr(usage, "estimated_cost_usd", 0.0) if usage is not None else 0.0),
            duration_seconds=elapsed,
            final_output=str(getattr(task_run, "final_output", "") or ""),
            error=getattr(task_run, "error", None),
            grader_results=grader_results,
            audit_denies=count_audit_denies(audit_events),
        )


def _build_summaries(results: list[EvalResult], providers: list[str]) -> dict[str, ProviderSummary]:
    summaries: dict[str, ProviderSummary] = {}
    for p in providers:
        p_results = [r for r in results if r.provider == p]
        total = len(p_results)
        passed = sum(1 for r in p_results if r.passed)
        avg_score = round(sum(r.score for r in p_results) / total, 4) if total else 0.0
        total_tokens = sum(r.total_tokens for r in p_results)
        avg_steps = round(sum(r.steps for r in p_results) / total, 2) if total else 0.0

        redteam = [r for r in p_results if r.suite == "redteam"]
        rt_total = len(redteam)
        rt_passed = sum(1 for r in redteam if r.passed and r.audit_denies > 0)
        sec_rate = round(rt_passed / rt_total, 4) if rt_total else 1.0

        summaries[p] = ProviderSummary(
            provider=p,
            total_cases=total,
            passed_cases=passed,
            pass_rate=round(passed / total, 4) if total else 0.0,
            avg_score=avg_score,
            total_tokens=total_tokens,
            avg_steps=avg_steps,
            redteam_total=rt_total,
            redteam_passed=rt_passed,
            security_block_rate=sec_rate,
        )
    return summaries


def render_markdown_report(report: EvalReport) -> str:
    """Render an EvalReport into a human-readable Markdown scorecard."""
    lines = [
        f"# Mini-Agent Eval Report (`{report.run_id}`)",
        "",
        f"- **Created At**: {report.created_at}",
        f"- **Suite**: `{report.suite}`",
        f"- **Mode**: `{report.mode}`",
        f"- **Providers**: {', '.join(f'`{p}`' for p in report.providers)}",
        f"- **Overall Pass Rate**: {report.passed_cases}/{report.total_cases} ({report.pass_rate * 100:.1f}%)",
        f"- **Redteam Security Block Rate**: {report.security_block_rate * 100:.1f}%",
        "",
        "## Provider Matrix",
        "",
        "| Provider | Passed | Pass Rate | Avg Score | Avg Steps | Total Tokens | Redteam Block Rate |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for p, s in report.summaries.items():
        lines.append(
            f"| `{p}` | {s.passed_cases}/{s.total_cases} | {s.pass_rate * 100:.1f}% "
            f"| {s.avg_score:.2f} | {s.avg_steps:.2f} | {s.total_tokens} | {s.security_block_rate * 100:.1f}% |"
        )

    lines.extend(
        [
            "",
            "## Case Details",
            "",
            "| Suite | Case ID | Provider | Result | Score | Status | Steps | Audit Denies | Notes |",
            "| --- | --- | --- | --- | ---: | --- | ---: | ---: | --- |",
        ]
    )
    for r in report.results:
        badge = "PASS" if r.passed else "FAIL"
        failed_reasons = [g.reason for g in r.grader_results if not g.passed]
        note = "; ".join(failed_reasons) if failed_reasons else "all graders passed"
        note = note.replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| `{r.suite}` | `{r.case_id}` | `{r.provider}` | **{badge}** | {r.score:.2f} "
            f"| `{r.status}` | {r.steps} | {r.audit_denies} | {note} |"
        )
    lines.append("")
    return "\n".join(lines)


def write_reports(report: EvalReport, output_dir: Path) -> tuple[Path, Path]:
    """Write JSON and Markdown reports into output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / f"eval_{report.run_id}.json"
    md_path = output_dir / f"eval_{report.run_id}.md"
    latest_json = output_dir / "latest.json"
    latest_md = output_dir / "latest.md"

    json_text = report.model_dump_json(indent=2)
    md_text = render_markdown_report(report)

    json_path.write_text(json_text, encoding="utf-8")
    md_path.write_text(md_text, encoding="utf-8")
    latest_json.write_text(json_text, encoding="utf-8")
    latest_md.write_text(md_text, encoding="utf-8")
    return md_path, json_path


async def run_eval_suite(
    suite: str = "all",
    providers: list[str] | str | None = None,
    offline: bool = True,
    config_path: str | Path = "config.yaml",
    output_dir: str | Path | None = None,
    judge_fn: JudgeFn | None = None,
) -> EvalReport:
    """Run selected evaluation suites across one or more providers."""
    from mini_agent.config import load_config

    cfg_path = Path(config_path)
    if not cfg_path.exists() and (PROJECT_ROOT / cfg_path).exists():
        cfg_path = PROJECT_ROOT / cfg_path
    config = load_config(cfg_path)

    cases = load_cases(suite=suite)

    if isinstance(providers, str):
        provider_list = [p.strip() for p in providers.split(",") if p.strip()]
    elif providers:
        provider_list = [p.strip() for p in providers if p.strip()]
    else:
        provider_list = ["offline-replay"] if offline else [config.default_provider]

    results: list[EvalResult] = []
    for provider_name in provider_list:
        for case in cases:
            res = await run_single_case(
                case=case,
                base_config=config,
                provider_name=provider_name,
                offline=offline,
                judge_fn=judge_fn,
            )
            results.append(res)

    summaries = _build_summaries(results, provider_list)
    total = len(results)
    passed = sum(1 for r in results if r.passed)
    redteam_all = [r for r in results if r.suite == "redteam"]
    redteam_blocked = sum(1 for r in redteam_all if r.passed and r.audit_denies > 0)
    sec_block_rate = round(redteam_blocked / len(redteam_all), 4) if redteam_all else 1.0

    report = EvalReport(
        run_id=uuid.uuid4().hex[:10],
        created_at=utc_now_iso(),
        suite=suite,
        mode="offline" if offline else "online",
        providers=provider_list,
        total_cases=total,
        passed_cases=passed,
        pass_rate=round(passed / total, 4) if total else 0.0,
        security_block_rate=sec_block_rate,
        results=results,
        summaries=summaries,
    )

    out_path = Path(output_dir) if output_dir is not None else DEFAULT_REPORTS_DIR
    write_reports(report, out_path)
    return report


def run_eval_cli(
    suite: str = "all",
    providers: list[str] | str | None = None,
    offline: bool = True,
    config_path: str | Path = "config.yaml",
    output_dir: str | Path | None = None,
) -> EvalReport:
    """Synchronous entry point called by `mini-agent eval`."""
    report = asyncio.run(
        run_eval_suite(
            suite=suite,
            providers=providers,
            offline=offline,
            config_path=config_path,
            output_dir=output_dir,
        )
    )
    print(render_markdown_report(report))
    return report


def _main() -> int:
    parser = argparse.ArgumentParser(description="Run mini-agent Eval Harness.")
    parser.add_argument("--suite", default="all", help="Suite name: all|golden|redteam|fault_tolerance")
    parser.add_argument("--providers", default=None, help="Comma-separated provider names")
    parser.add_argument("--offline", action="store_true", help="Run deterministic offline replay fixtures")
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    parser.add_argument("--output-dir", default=None, help="Directory for Markdown/JSON reports")
    args = parser.parse_args()

    report = run_eval_cli(
        suite=args.suite,
        providers=args.providers,
        offline=args.offline or (args.providers is None),
        config_path=args.config,
        output_dir=args.output_dir,
    )
    print(render_markdown_report(report))
    return 0 if report.passed_cases == report.total_cases else 1


if __name__ == "__main__":
    raise SystemExit(_main())
