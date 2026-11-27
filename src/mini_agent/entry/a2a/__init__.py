"""A2A (Agent-to-Agent) 协议预留扩展位。

首期保持极简，仅提供标准的 ``AgentCard`` 数据模型与构建函数，不强行引入复杂的多 Agent 编排。

二期扩展指引（零侵入接入现有架构）：
1. 服务发现：在 ``src/mini_agent/entry/api.py`` 中新增
   ``GET /.well-known/agent.json`` 路由，直接返回
   ``build_agent_card(runtime.config, runtime.tool_registry).model_dump()``。
2. 任务协议：新增 JSON-RPC 2.0 入口（例如 ``POST /a2a``），将
   - ``tasks/send``          -> ``TaskManager.submit(..., wait=True)``
   - ``tasks/sendSubscribe`` -> ``TaskManager.submit(...)`` + ``TaskManager.subscribe(...)`` (SSE)
   - ``tasks/get``           -> ``TaskManager.get(task_id)``
   - ``tasks/cancel``        -> ``TaskManager.cancel(task_id)``
   由于 ``TaskStatus``（submitted / working / input_required / completed / failed / canceled）
   已与 A2A 规范对齐，无需改动核心运行时即可完成协议适配。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from mini_agent.config import AppConfig


class AgentSkill(BaseModel):
    """A2A AgentCard 中的单个能力/技能声明。"""

    id: str
    name: str
    description: str = ""
    tags: list[str] = Field(default_factory=list)


class AgentCapabilities(BaseModel):
    """A2A AgentCard 中的能力开关声明。"""

    streaming: bool = True
    push_notifications: bool = False
    state_transition_history: bool = True


class AgentCard(BaseModel):
    """对齐 A2A 规范的 Agent 名片模型（供 /.well-known/agent.json 返回）。"""

    name: str = "mini-agent"
    description: str = "轻量、安全、可观测、可评测的通用 AI Agent 运行时"
    version: str = "0.1.0"
    url: str = "http://localhost:8000"
    protocol_version: str = "0.2"
    capabilities: AgentCapabilities = Field(default_factory=AgentCapabilities)
    default_input_modes: list[str] = Field(default_factory=lambda: ["text/plain"])
    default_output_modes: list[str] = Field(default_factory=lambda: ["text/plain"])
    skills: list[AgentSkill] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


def build_agent_card(
    config: AppConfig,
    tools: Any,
    *,
    base_url: str = "http://localhost:8000",
    version: str = "0.1.0",
) -> AgentCard:
    """根据当前配置和已注册工具列表生成 A2A AgentCard。

    ``tools`` 既可以是 ``ToolRegistry`` 实例（自动调用 ``list_specs()``），
    也可以是 ``ToolSpec`` / 字典 / 工具名字符串列表。
    """
    specs = tools.list_specs() if hasattr(tools, "list_specs") else list(tools or [])
    skills: list[AgentSkill] = []
    for item in specs:
        if isinstance(item, str):
            skills.append(AgentSkill(id=item, name=item, tags=["tool"]))
        elif isinstance(item, dict):
            name = str(item.get("name", "unknown"))
            skills.append(
                AgentSkill(
                    id=name,
                    name=name,
                    description=str(item.get("description", "")),
                    tags=["tool"],
                )
            )
        else:
            name = str(getattr(item, "name", "unknown"))
            desc = str(getattr(item, "description", ""))
            skills.append(AgentSkill(id=name, name=name, description=desc, tags=["tool"]))

    return AgentCard(
        name="mini-agent",
        version=version,
        url=base_url,
        capabilities=AgentCapabilities(
            streaming=True,
            push_notifications=False,
            state_transition_history=True,
        ),
        skills=skills,
        metadata={
            "default_provider": config.default_provider,
            "available_providers": sorted(config.providers.keys()),
        },
    )


__all__ = [
    "AgentCapabilities",
    "AgentCard",
    "AgentSkill",
    "build_agent_card",
]
