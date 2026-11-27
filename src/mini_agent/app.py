"""运行时组装层：把配置、Provider、双层沙箱、审计、Hook、工具与 HarnessRunner 装配为完整运行时。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mini_agent.audit.hook import AuditHook
from mini_agent.audit.logger import AuditLogger
from mini_agent.config import AppConfig, load_config
from mini_agent.harness.hooks import HookPipeline
from mini_agent.harness.prompt import PromptAssembler
from mini_agent.harness.replay import RecordingLLMProvider, ReplayLLMProvider
from mini_agent.harness.runner import HarnessRunner
from mini_agent.providers.base import LLMProvider
from mini_agent.providers.factory import create_provider
from mini_agent.sandbox.filesystem import FilesystemSandbox
from mini_agent.sandbox.hook import SandboxHook
from mini_agent.sandbox.network import NetworkSandbox
from mini_agent.tools.builtin import build_default_registry
from mini_agent.tools.registry import ToolRegistry


@dataclass
class AgentRuntime:
    """汇总 Agent 运行所需的全部组件，作为 CLI / API / 评测台的统一入口对象。"""

    config: AppConfig
    provider_name: str
    provider: LLMProvider
    tool_registry: ToolRegistry
    fs_sandbox: FilesystemSandbox
    net_sandbox: NetworkSandbox
    audit_logger: AuditLogger
    hooks: HookPipeline
    prompt_assembler: PromptAssembler
    runner: HarnessRunner

    def create_runner_for_provider(self, provider_name: str | None = None) -> HarnessRunner:
        """按需返回执行器：未切换 Provider 时复用默认 runner，否则按配置动态创建。"""
        if not provider_name or provider_name == self.provider_name:
            return self.runner
        if provider_name not in self.config.providers:
            available = ", ".join(sorted(self.config.providers.keys()))
            raise ValueError(f"未知的 Provider: {provider_name!r}，可选: {available}")
        provider = create_provider(provider_name, self.config)
        return HarnessRunner(
            config=self.config,
            provider=provider,
            tool_registry=self.tool_registry,
            hooks=self.hooks,
            prompt_assembler=self.prompt_assembler,
            provider_name=provider_name,
        )


def _resolve_config_path(config_path: str | Path | None) -> Path:
    """解析配置文件路径：默认使用 config.yaml，可通过环境变量 MINI_AGENT_CONFIG 覆盖。"""
    env_path = os.environ.get("MINI_AGENT_CONFIG")
    if config_path is None:
        return Path(env_path or "config.yaml")
    if str(config_path) == "config.yaml" and env_path:
        return Path(env_path)
    return Path(config_path)


def build_runtime(
    config_path: str | Path = "config.yaml",
    provider_override: str | None = None,
    llm_provider_instance: LLMProvider | None = None,
    record_path: str | Path | None = None,
    replay_path: str | Path | None = None,
    *,
    config: AppConfig | None = None,
) -> AgentRuntime:
    """构建并返回组装完毕的 ``AgentRuntime``。

    Provider 优先级：
    1. ``replay_path``：使用 ``ReplayLLMProvider`` 离线确定性回放；
    2. ``llm_provider_instance``：直接使用外部注入的 Provider（单测/评测常用）；
    3. ``create_provider(provider_name, app_config)``：按配置实例化真实模型 Provider。
    若指定了 ``record_path``（且未处于 replay 模式），会用 ``RecordingLLMProvider`` 包装录制。
    """
    app_config = config if config is not None else load_config(_resolve_config_path(config_path))
    provider_name = provider_override or app_config.default_provider

    if replay_path is not None:
        if hasattr(ReplayLLMProvider, "from_file"):
            provider: LLMProvider = ReplayLLMProvider.from_file(Path(replay_path))
        else:
            provider = ReplayLLMProvider(Path(replay_path))
    elif llm_provider_instance is not None:
        provider = llm_provider_instance
    else:
        provider = create_provider(provider_name, app_config)

    if record_path is not None and replay_path is None:
        provider = RecordingLLMProvider(provider, Path(record_path))

    fs_sandbox = FilesystemSandbox(
        workspace_dir=app_config.sandbox.workspace_dir,
        max_file_bytes=app_config.sandbox.max_file_bytes,
    )
    net_sandbox = NetworkSandbox(app_config.sandbox)
    audit_logger = AuditLogger(
        Path(app_config.audit.log_path),
        workspace_dir=app_config.sandbox.workspace_dir,
    )

    sandbox_hook = SandboxHook(
        fs_sandbox=fs_sandbox,
        net_sandbox=net_sandbox,
        config=app_config.sandbox,
    )
    audit_hook = AuditHook(logger=audit_logger)
    hooks = HookPipeline([sandbox_hook, audit_hook])

    tool_registry = build_default_registry(
        config=app_config,
        fs_sandbox=fs_sandbox,
        net_sandbox=net_sandbox,
    )
    prompt_assembler = PromptAssembler(app_config.prompts)

    runner = HarnessRunner(
        config=app_config,
        provider=provider,
        tool_registry=tool_registry,
        hooks=hooks,
        prompt_assembler=prompt_assembler,
        provider_name=provider_name,
    )

    return AgentRuntime(
        config=app_config,
        provider_name=provider_name,
        provider=provider,
        tool_registry=tool_registry,
        fs_sandbox=fs_sandbox,
        net_sandbox=net_sandbox,
        audit_logger=audit_logger,
        hooks=hooks,
        prompt_assembler=prompt_assembler,
        runner=runner,
    )


__all__ = ["AgentRuntime", "build_runtime"]
