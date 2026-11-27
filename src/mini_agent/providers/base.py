"""Abstract base class for LLM providers and cost estimation helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
import inspect
from typing import Any

from mini_agent.core.models import LLMResponse, Message

DeltaCallback = Callable[[str], Any]


async def emit_delta(on_delta: DeltaCallback | None, text: str) -> None:
    """Invoke an optional sync or async delta callback with a non-empty text chunk."""
    if on_delta is None or not text:
        return
    maybe_coro = on_delta(text)
    if inspect.isawaitable(maybe_coro):
        await maybe_coro


async def call_generate_stream(
    provider: LLMProvider,
    *,
    messages: list[Message],
    tools: list[dict[str, Any]] | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    on_delta: DeltaCallback | None = None,
    on_reasoning_delta: DeltaCallback | None = None,
) -> LLMResponse:
    """Invoke ``provider.generate_stream`` with backwards compatibility for providers without ``on_reasoning_delta``."""
    kwargs: dict[str, Any] = {
        "messages": messages,
        "tools": tools,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "on_delta": on_delta,
    }
    try:
        sig = inspect.signature(provider.generate_stream)
        accepts_reasoning = "on_reasoning_delta" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD
            for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_reasoning = False

    if accepts_reasoning:
        kwargs["on_reasoning_delta"] = on_reasoning_delta

    return await provider.generate_stream(**kwargs)

# Conservative USD prices per 1M tokens: (input_per_1m, output_per_1m)
_MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1": (2.00, 8.00),
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
    "claude-3-5-sonnet": (3.00, 15.00),
    "claude-3-5-haiku": (0.80, 4.00),
    "claude-3-7-sonnet": (3.00, 15.00),
    "minimax-m3.1-flash": (0.10, 0.40),
    "minimax": (0.20, 0.80),
}


def estimate_cost_usd(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    *,
    input_cost_per_1m: float | None = None,
    output_cost_per_1m: float | None = None,
) -> float:
    """Estimate USD cost for a completion using configured rates or known model prefixes."""
    default_in, default_out = 0.0, 0.0
    model_lower = model.lower()
    for prefix, (in_price, out_price) in _MODEL_PRICING_PER_1M.items():
        if prefix in model_lower:
            default_in, default_out = in_price, out_price
            break

    in_rate = default_in if input_cost_per_1m is None else input_cost_per_1m
    out_rate = default_out if output_cost_per_1m is None else output_cost_per_1m
    if in_rate == 0.0 and out_rate == 0.0:
        return 0.0
    cost = (prompt_tokens * in_rate + completion_tokens * out_rate) / 1_000_000
    return round(cost, 8)


class LLMProvider(ABC):
    """Unified async interface implemented by all LLM providers."""

    name: str = "base"

    @abstractmethod
    async def generate(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        """Generate a single assistant turn (text and/or tool calls)."""

    async def generate_stream(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        on_delta: DeltaCallback | None = None,
        on_reasoning_delta: DeltaCallback | None = None,
    ) -> LLMResponse:
        """Stream assistant text/reasoning deltas and return the final LLMResponse.

        Default implementation delegates to `generate(...)` so existing custom/mock
        providers remain 100% backwards compatible.
        """
        return await self.generate(
            messages=messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    async def aclose(self) -> None:
        """Release underlying HTTP/SDK resources if any."""
        return None


__all__ = [
    "DeltaCallback",
    "LLMProvider",
    "call_generate_stream",
    "emit_delta",
    "estimate_cost_usd",
]
