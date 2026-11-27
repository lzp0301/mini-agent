"""OpenAI-compatible LLM provider (OpenAI, DeepSeek, Ollama, vLLM, etc.)."""

from __future__ import annotations

import inspect
import json
import os
from typing import Any

from openai import APIStatusError, AsyncOpenAI, BadRequestError

from mini_agent.config import ProviderConfig
from mini_agent.core.models import LLMResponse, Message, ToolCall, Usage
from mini_agent.providers.base import (
    DeltaCallback,
    LLMProvider,
    emit_delta,
    estimate_cost_usd,
)


def _messages_to_openai(messages: list[Message]) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "assistant" and msg.tool_calls:
            item: dict[str, Any] = {
                "role": "assistant",
                "content": msg.content or None,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                        },
                    }
                    for tc in msg.tool_calls
                ],
            }
            payload.append(item)
        elif msg.role == "tool":
            item = {
                "role": "tool",
                "tool_call_id": msg.tool_call_id or "",
                "content": msg.content,
            }
            if msg.name:
                item["name"] = msg.name
            payload.append(item)
        else:
            payload.append({"role": msg.role, "content": msg.content})
    return payload


def _get_extra_field(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(key)
    val = getattr(obj, key, None)
    if val is not None:
        return val
    model_extra = getattr(obj, "model_extra", None)
    if isinstance(model_extra, dict):
        return model_extra.get(key)
    return None


def _extract_reasoning_text(obj: Any) -> str:
    """Extract reasoning/thinking text from OpenAI-compatible message or delta objects."""
    if obj is None:
        return ""
    for key in ("reasoning_content", "reasoning"):
        val = _get_field_str(obj, key)
        if val:
            return val
    details = _get_extra_field(obj, "reasoning_details")
    if isinstance(details, str) and details:
        return details
    if isinstance(details, list):
        parts: list[str] = []
        for item in details:
            if isinstance(item, dict):
                txt = item.get("text") or item.get("content") or ""
            else:
                txt = getattr(item, "text", None) or getattr(item, "content", None) or ""
            if isinstance(txt, str) and txt:
                parts.append(txt)
        return "".join(parts)
    return ""


def _get_field_str(obj: Any, key: str) -> str:
    val = _get_extra_field(obj, key)
    return val if isinstance(val, str) and val else ""


class _ThinkTagStreamSplitter:
    """Incremental splitter separating ``<think>...</think>`` spans from streamed content."""

    _OPEN_TAG = "<think>"
    _CLOSE_TAG = "</think>"

    def __init__(self) -> None:
        self.in_think = False
        self._buf = ""

    @staticmethod
    def _suffix_prefix_len(text: str, tag: str) -> int:
        max_len = min(len(text), len(tag) - 1)
        for length in range(max_len, 0, -1):
            if text.endswith(tag[:length]):
                return length
        return 0

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        if not chunk:
            return []
        self._buf += chunk
        out: list[tuple[str, str]] = []
        while self._buf:
            tag = self._CLOSE_TAG if self.in_think else self._OPEN_TAG
            idx = self._buf.find(tag)
            if idx != -1:
                if idx > 0:
                    kind = "reasoning" if self.in_think else "content"
                    out.append((kind, self._buf[:idx]))
                self._buf = self._buf[idx + len(tag) :]
                self.in_think = not self.in_think
                continue
            keep = self._suffix_prefix_len(self._buf, tag)
            emit_len = len(self._buf) - keep
            if emit_len > 0:
                kind = "reasoning" if self.in_think else "content"
                out.append((kind, self._buf[:emit_len]))
                self._buf = self._buf[emit_len:]
            break
        return out

    def flush(self) -> list[tuple[str, str]]:
        if not self._buf:
            return []
        kind = "reasoning" if self.in_think else "content"
        rem = self._buf
        self._buf = ""
        return [(kind, rem)]


def _split_think_tags(text: str) -> tuple[str, str]:
    """Split ``<think>...</think>`` blocks out of a complete content string."""
    if not text or "<think>" not in text:
        return "", text
    splitter = _ThinkTagStreamSplitter()
    events = splitter.feed(text) + splitter.flush()
    reasoning_parts: list[str] = []
    content_parts: list[str] = []
    for kind, part in events:
        if kind == "reasoning":
            reasoning_parts.append(part)
        else:
            content_parts.append(part)
    clean_content = "".join(content_parts)
    if reasoning_parts:
        clean_content = clean_content.lstrip("\n")
    return "".join(reasoning_parts).strip(), clean_content


def _parse_arguments(raw_args: str | dict[str, Any] | None) -> dict[str, Any]:
    if raw_args is None:
        return {}
    if isinstance(raw_args, dict):
        return raw_args
    if not raw_args.strip():
        return {}
    try:
        parsed = json.loads(raw_args)
        if isinstance(parsed, dict):
            return parsed
        return {"value": parsed}
    except json.JSONDecodeError:
        return {"_raw_arguments": raw_args}


class OpenAICompatProvider(LLMProvider):
    """Provider backed by the OpenAI Chat Completions API (and compatible endpoints)."""

    def __init__(
        self,
        config: ProviderConfig,
        name: str = "openai_compatible",
        api_key: str | None = None,
        client: AsyncOpenAI | None = None,
    ) -> None:
        self.config = config
        self.name = name
        self._explicit_api_key = api_key
        self._client = client

    def _get_client(self) -> AsyncOpenAI:
        if self._client is not None:
            return self._client

        resolved_key = self._explicit_api_key or os.environ.get(
            self.config.api_key_env, ""
        )
        if not resolved_key:
            if self.config.base_url:
                # Local endpoints (e.g. Ollama/vLLM) often ignore API keys.
                resolved_key = "not-required"
            else:
                raise RuntimeError(
                    f"Missing API key for provider '{self.name}': "
                    f"environment variable '{self.config.api_key_env}' is not set."
                )

        self._client = AsyncOpenAI(
            api_key=resolved_key,
            base_url=self.config.base_url,
            timeout=self.config.timeout_seconds,
        )
        return self._client

    async def generate(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        client = self._get_client()
        kwargs: dict[str, Any] = {
            "model": self.config.model,
            "messages": _messages_to_openai(messages),
            "temperature": (
                self.config.temperature if temperature is None else temperature
            ),
            "max_tokens": (
                self.config.max_tokens if max_tokens is None else max_tokens
            ),
        }
        if tools:
            kwargs["tools"] = tools

        response = await client.chat.completions.create(**kwargs)
        choice = response.choices[0]
        message = choice.message

        tool_calls: list[ToolCall] = []
        if message.tool_calls:
            for idx, tc in enumerate(message.tool_calls):
                tool_calls.append(
                    ToolCall(
                        id=tc.id or f"call_{idx}",
                        name=tc.function.name,
                        arguments=_parse_arguments(tc.function.arguments),
                    )
                )

        prompt_tokens = getattr(response.usage, "prompt_tokens", 0) or 0
        completion_tokens = getattr(response.usage, "completion_tokens", 0) or 0
        total_tokens = (
            getattr(response.usage, "total_tokens", 0)
            or (prompt_tokens + completion_tokens)
        )
        raw_model = response.model or self.config.model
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

        raw_content = message.content or ""
        extracted_reasoning = _extract_reasoning_text(message)
        tag_reasoning, clean_content = _split_think_tags(raw_content)
        reasoning_text = extracted_reasoning or tag_reasoning

        return LLMResponse(
            content=clean_content,
            reasoning=reasoning_text,
            tool_calls=tool_calls,
            usage=usage,
            finish_reason=choice.finish_reason or "stop",
            raw_model=raw_model,
        )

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
        kwargs: dict[str, Any] = {
            "model": self.config.model,
            "messages": _messages_to_openai(messages),
            "temperature": (
                self.config.temperature if temperature is None else temperature
            ),
            "max_tokens": (
                self.config.max_tokens if max_tokens is None else max_tokens
            ),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            kwargs["tools"] = tools

        try:
            stream = await client.chat.completions.create(**kwargs)
        except BadRequestError:
            kwargs.pop("stream_options", None)
            stream = await client.chat.completions.create(**kwargs)
        except APIStatusError as exc:
            if exc.status_code == 400 and "stream_options" in kwargs:
                kwargs.pop("stream_options", None)
                stream = await client.chat.completions.create(**kwargs)
            else:
                raise

        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        think_splitter = _ThinkTagStreamSplitter()
        tool_call_acc: dict[int, dict[str, Any]] = {}
        prompt_tokens = 0
        completion_tokens = 0
        total_tokens = 0
        finish_reason = ""
        raw_model = self.config.model

        try:
            async for chunk in stream:
                chunk_model = getattr(chunk, "model", None)
                if chunk_model:
                    raw_model = chunk_model

                chunk_usage = getattr(chunk, "usage", None)
                if chunk_usage is not None:
                    prompt_tokens = getattr(chunk_usage, "prompt_tokens", 0) or prompt_tokens
                    completion_tokens = (
                        getattr(chunk_usage, "completion_tokens", 0) or completion_tokens
                    )
                    total_tokens = (
                        getattr(chunk_usage, "total_tokens", 0)
                        or (prompt_tokens + completion_tokens)
                    )

                choices = getattr(chunk, "choices", None)
                if not choices:
                    continue
                choice = choices[0]
                if getattr(choice, "finish_reason", None):
                    finish_reason = choice.finish_reason

                delta = getattr(choice, "delta", None)
                if delta is None:
                    continue

                delta_reasoning = _extract_reasoning_text(delta)
                if delta_reasoning:
                    reasoning_parts.append(delta_reasoning)
                    await emit_delta(on_reasoning_delta, delta_reasoning)

                delta_content = getattr(delta, "content", None)
                if delta_content:
                    for kind, piece in think_splitter.feed(delta_content):
                        if kind == "reasoning":
                            reasoning_parts.append(piece)
                            await emit_delta(on_reasoning_delta, piece)
                        else:
                            content_parts.append(piece)
                            await emit_delta(on_delta, piece)

                delta_tool_calls = getattr(delta, "tool_calls", None)
                if delta_tool_calls:
                    for tc_delta in delta_tool_calls:
                        idx = getattr(tc_delta, "index", None)
                        if idx is None:
                            idx = len(tool_call_acc)
                        slot = tool_call_acc.setdefault(
                            idx, {"id": "", "name": "", "arguments_parts": []}
                        )
                        tc_id = getattr(tc_delta, "id", None)
                        if tc_id:
                            slot["id"] = tc_id
                        fn = getattr(tc_delta, "function", None)
                        if fn is not None:
                            fn_name = getattr(fn, "name", None)
                            if fn_name:
                                slot["name"] += fn_name
                            fn_args = getattr(fn, "arguments", None)
                            if fn_args:
                                slot["arguments_parts"].append(fn_args)
        finally:
            close_fn = getattr(stream, "close", None)
            if callable(close_fn):
                maybe_coro = close_fn()
                if inspect.isawaitable(maybe_coro):
                    await maybe_coro

        for kind, piece in think_splitter.flush():
            if kind == "reasoning":
                reasoning_parts.append(piece)
                await emit_delta(on_reasoning_delta, piece)
            else:
                content_parts.append(piece)
                await emit_delta(on_delta, piece)

        tool_calls: list[ToolCall] = []
        for idx, slot in sorted(tool_call_acc.items()):
            if not slot["name"]:
                continue
            tool_calls.append(
                ToolCall(
                    id=slot["id"] or f"call_{idx}",
                    name=slot["name"],
                    arguments=_parse_arguments("".join(slot["arguments_parts"])),
                )
            )

        if total_tokens == 0 and (prompt_tokens or completion_tokens):
            total_tokens = prompt_tokens + completion_tokens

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

        final_content = "".join(content_parts)
        final_reasoning = "".join(reasoning_parts)
        if final_reasoning and final_content.startswith("\n") and "<think>" not in final_content:
            final_content = final_content.lstrip("\n")

        return LLMResponse(
            content=final_content,
            reasoning=final_reasoning,
            tool_calls=tool_calls,
            usage=usage,
            finish_reason=finish_reason or ("tool_calls" if tool_calls else "stop"),
            raw_model=raw_model,
        )

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()


__all__ = ["OpenAICompatProvider"]
