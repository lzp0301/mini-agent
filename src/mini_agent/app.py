"""运行时组装层：把配置、Provider、双层沙箱、审计、Hook、工具与 HarnessRunner 装配为完整运行时。"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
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
from mini_agent.tools.base import Tool, ToolProvider
from mini_agent.tools.builtin import build_default_registry
from mini_agent.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)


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
    mcp_providers: list[Any] = field(default_factory=list)
    _mcp_connected: bool = field(default=False, repr=False)
    _mcp_tool_names: set[str] = field(default_factory=set, repr=False)
    _mcp_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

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

    async def aconnect_mcp(
        self,
        extra_providers: list[ToolProvider] | None = None,
    ) -> list[Tool]:
        """幂等且并发安全地挂载已启用的 MCP servers 及可选额外 ToolProvider。

        若未启用任何 MCP server 且无 ``extra_providers``，零开销直接返回 ``[]``。
        若挂载过程中任一 provider 失败或任务被取消（含 ``asyncio.CancelledError``），
        会自动逆序关闭本轮已打开的 provider 并回滚已注册工具，防止子进程或网络连接泄漏。
        """
        async with self._mcp_lock:
            configured_providers: list[ToolProvider] = []
            if not self._mcp_connected:
                mcp_cfg = getattr(self.config, "mcp", None)
                has_enabled = bool(
                    mcp_cfg and any(getattr(srv, "enabled", False) for srv in mcp_cfg.servers)
                )
                if has_enabled:
                    from mini_agent.tools.mcp import build_mcp_providers

                    configured_providers = list(
                        build_mcp_providers(self.config, net_sandbox=self.net_sandbox)
                    )

            providers_to_register: list[ToolProvider] = [
                *configured_providers,
                *(extra_providers or []),
            ]
            if not providers_to_register:
                self._mcp_connected = True
                return []

            existing_tools = {tool.name: tool for tool in self.tool_registry.list_tools()}
            registered_tools: list[Tool] = []
            registered_names: list[str] = []
            opened_closables: list[Any] = []
            try:
                for provider in providers_to_register:
                    closable = hasattr(provider, "aclose") and callable(provider.aclose)
                    try:
                        tools = await self.tool_registry.register_provider(
                            provider,
                            overwrite=False,
                        )
                    except BaseException:
                        if closable:
                            try:
                                await provider.aclose()
                            except Exception:
                                logger.warning(
                                    "回滚关闭 MCP provider %r 失败", provider, exc_info=True
                                )
                        raise
                    registered_tools.extend(tools)
                    registered_names.extend(tool.name for tool in tools)
                    if closable:
                        opened_closables.append(provider)
            except BaseException:
                for opened in reversed(opened_closables):
                    try:
                        await opened.aclose()
                    except Exception:
                        logger.warning(
                            "回滚关闭已打开 MCP provider %r 失败", opened, exc_info=True
                        )
                for name in list(self.tool_registry.list_names()):
                    if name not in existing_tools:
                        self.tool_registry.unregister(name)
                for name, prev_tool in existing_tools.items():
                    if self.tool_registry.get(name) is not prev_tool:
                        self.tool_registry.register(prev_tool)
                raise

            self.mcp_providers.extend(opened_closables)
            self._mcp_tool_names.update(registered_names)
            self._mcp_connected = True
            return registered_tools

    async def aclose(self) -> None:
        """幂等关闭所有已挂载的 MCP Provider、注销已挂载 MCP 工具并复位连接状态。"""
        async with self._mcp_lock:
            providers = list(self.mcp_providers)
            tool_names = list(self._mcp_tool_names)
            self.mcp_providers.clear()
            self._mcp_tool_names.clear()
            self._mcp_connected = False
            for name in tool_names:
                self.tool_registry.unregister(name)
            for provider in reversed(providers):
                aclose_fn = getattr(provider, "aclose", None)
                if callable(aclose_fn):
                    try:
                        await aclose_fn()
                    except Exception:
                        logger.warning("关闭 MCP provider %r 时发生异常", provider, exc_info=True)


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


async def abuild_runtime(
    config_path: str | Path = "config.yaml",
    provider_override: str | None = None,
    llm_provider_instance: LLMProvider | None = None,
    record_path: str | Path | None = None,
    replay_path: str | Path | None = None,
    *,
    config: AppConfig | None = None,
    extra_providers: list[ToolProvider] | None = None,
) -> AgentRuntime:
    """异步构建 ``AgentRuntime``，并自动挂载已启用的 MCP servers 及可选 ``extra_providers``。"""
    rt = build_runtime(
        config_path=config_path,
        provider_override=provider_override,
        llm_provider_instance=llm_provider_instance,
        record_path=record_path,
        replay_path=replay_path,
        config=config,
    )
    await rt.aconnect_mcp(extra_providers=extra_providers)
    return rt


__all__ = ["AgentRuntime", "abuild_runtime", "build_runtime"]
