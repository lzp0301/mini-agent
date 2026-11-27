"""Provider factory for creating configured LLMProvider instances."""

from __future__ import annotations

from mini_agent.config import AppConfig
from mini_agent.providers.anthropic import AnthropicProvider
from mini_agent.providers.base import LLMProvider
from mini_agent.providers.openai_compat import OpenAICompatProvider


def create_provider(name: str, config: AppConfig) -> LLMProvider:
    """Create an LLMProvider instance from AppConfig by provider name."""
    if name not in config.providers:
        available = ", ".join(sorted(config.providers.keys())) or "<none>"
        raise ValueError(
            f"Unknown provider '{name}'. Available providers: {available}"
        )

    provider_cfg = config.providers[name]
    if provider_cfg.type == "openai_compatible":
        return OpenAICompatProvider(config=provider_cfg, name=name)
    if provider_cfg.type == "anthropic":
        return AnthropicProvider(config=provider_cfg, name=name)

    raise ValueError(f"Unsupported provider type: {provider_cfg.type}")


__all__ = ["create_provider"]
