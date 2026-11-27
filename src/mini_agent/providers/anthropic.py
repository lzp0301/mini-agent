"""Anthropic Messages API LLM provider."""

from __future__ import annotations

import os
from typing import Any

from anthropic import AsyncAnthropic

from mini_agent.config import ProviderConfig
from mini_agent.core.models import LLMResponse, Message, ToolCall, Usage
from mini_agent.providers.base import (
    DeltaCallback,
    LLMProvider,
    emit_delta,
    estimate_cost_usd,
)


def _convert_tools_to_anthropic(
    tools: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if not tools:
        return []
    converted: list[dict[str, Any]] = []
    for tool in tools:
        if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
            fn = tool["function"]
            converted.append(
                {
                    "name": fn["name"],
                    "description": fn.get("description", ""),
                    "input_schema": fn.get(
                        "parameters", {"type": "object", "properties": {}}
                    ),
                }
            )
        else:
            converted.append(tool)
    return converted


def _messages_to_anthropic(
    messages: list[Message],
) -> tuple[str, list[dict[str, Any]]]:
    system_parts: list[str] = []
    converted: list[dict[str, Any]] = []

    for msg in messages:
        if msg.role == "system":
            if msg.content:
                system_parts.append(msg.content)
            continue

        if msg.role == "assistant":
            blocks: list[dict[str, Any]] = []
            if msg.content:
                blocks.append({"type": "text", "text": msg.content})
            for tc in msg.tool_calls:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": tc.id,
                        "name": tc.name,
                        "input": tc.arguments,
                    }
                )
            converted.append(
                {"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]}
            )
        elif msg.role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": msg.tool_call_id or "",
                "content": msg.content,
            }
            if (
                converted
                and converted[-1]["role"] == "user"
                and isinstance(converted[-1]["content"], list)
                and all(b.get("type") == "tool_result" for b in converted[-1]["content"])
            ):
                converted[-1]["content"].append(block)
            else:
                converted.append({"role": "user", "content": [block]})
        else:
            converted.append({"role": "user", "content": msg.content})

    return "\n\n".join(system_parts), converted


class AnthropicProvider(LLMProvider):
    """Provider backed by Anthropic's Messages API."""

    def __init__(
        self,
        config: ProviderConfig,
        name: str = "anthropic",
        api_key: str | None = None,
        client: AsyncAnthropic | None = None,
    ) -> None:
        self.config = config
        self.name = name
        self._explicit_api_key = api_key
        self._client = client

    def _get_client(self) -> AsyncAnthropic:
        if self._client is not None:
            return self._client

        resolved_key = self._explicit_api_key or os.environ.get(
            self.config.api_key_env, ""
        )
        if not resolved_key:
            raise RuntimeError(
                f"Missing API key for provider '{self.name}': "
                f"environment variable '{self.config.api_key_env}' is not set."
            )

        kwargs: dict[str, Any] = {
            "api_key": resolved_key,
            "timeout": self.config.timeout_seconds,
        }
        if self.config.base_url:
            kwargs["base_url"] = self.config.base_url
        self._client = AsyncAnthropic(**kwargs)
        return self._client

    def _build_request_kwargs(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None,
        temperature: float | None,
        max_tokens: int | None,
    ) -> dict[str, Any]:
        system_prompt, anthropic_messages = _messages_to_anthropic(messages)
        kwargs: dict[str, Any] = {
            "model": self.config.model,
            "messages": anthropic_messages,
            "temperature": (
                self.config.temperature if temperature is None else temperature
            ),
            "max_tokens": (
                self.config.max_tokens if max_tokens is None else max_tokens
            ),
        }
        if system_prompt:
            kwargs["system"] = system_prompt
        anthropic_tools = _convert_tools_to_anthropic(tools)
        if anthropic_tools:
            kwargs["tools"] = anthropic_tools
        return kwargs

    def _parse_response(self, response: Any) -> LLMResponse:
        text_parts: list[str] = []
        thinking_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        for block in response.content:
            block_type = getattr(block, "type", None)
            if block_type == "thinking":
                thinking_text = getattr(block, "thinking", "")
                if thinking_text:
                    thinking_parts.append(thinking_text)
            elif block_type == "text":
                text_parts.append(getattr(block, "text", ""))
            elif block_type == "tool_use":
                raw_input = getattr(block, "input", {})
                tool_calls.append(
                    ToolCall(
                        id=getattr(block, "id", "toolu_0"),
                        name=getattr(block, "name", ""),
                        arguments=dict(raw_input) if isinstance(raw_input, dict) else {},
                    )
                )

        prompt_tokens = getattr(response.usage, "input_tokens", 0) or 0
        completion_tokens = getattr(response.usage, "output_tokens", 0) or 0
        total_tokens = prompt_tokens + completion_tokens
        raw_model = getattr(response, "model", None) or self.config.model
        usage = Usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            estimated_cost_usd=estimate_cost_usd(
                raw_model,
                prompt_tokens,
                completion_tokens,
                input_cost_per_1m=self.config.input_cost_per_1m,
                output_cost_per_1m=self.config.output_cost_per_1m,
            ),
        )

        stop_reason = getattr(response, "stop_reason", None) or "stop"
        finish_reason = "tool_calls" if stop_reason == "tool_use" else stop_reason

        return LLMResponse(
            content="\n".join(text_parts),
            reasoning="\n".join(thinking_parts),
            tool_calls=tool_calls,
            usage=usage,
            finish_reason=finish_reason,
            raw_model=raw_model,
        )

    async def generate(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        client = self._get_client()
        kwargs = self._build_request_kwargs(messages, tools, temperature, max_tokens)
        response = await client.messages.create(**kwargs)
        return self._parse_response(response)

    async def generate_stream(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        on_delta: DeltaCallback | None = None,
        on_reasoning_delta: DeltaCallback | None = None,
    ) -> LLMResponse:
        client = self._get_client()
        kwargs = self._build_request_kwargs(messages, tools, temperature, max_tokens)
        async with client.messages.stream(**kwargs) as stream:
            if hasattr(stream, "__aiter__"):
                async for event in stream:
                    ev_type = getattr(event, "type", None)
                    if ev_type == "content_block_delta":
                        delta = getattr(event, "delta", None)
                        delta_type = getattr(delta, "type", None)
                        if delta_type == "thinking_delta":
                            thinking_chunk = getattr(delta, "thinking", "")
                            if thinking_chunk:
                                await emit_delta(on_reasoning_delta, thinking_chunk)
                        elif delta_type == "text_delta":
                            text_chunk = getattr(delta, "text", "")
                            if text_chunk:
                                await emit_delta(on_delta, text_chunk)
            else:
                async for text in stream.text_stream:
                    if text:
                        await emit_delta(on_delta, text)
            final_message = await stream.get_final_message()
        return self._parse_response(final_message)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()


__all__ = ["AnthropicProvider"]
