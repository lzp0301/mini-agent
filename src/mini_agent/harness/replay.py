"""Recording and deterministic offline Replay LLM providers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mini_agent.core.models import LLMResponse, Message, utc_now_iso
from mini_agent.providers.base import DeltaCallback, LLMProvider, call_generate_stream, emit_delta


class RecordingLLMProvider(LLMProvider):
    """Wraps a real LLMProvider and records every interaction into a JSON tape file."""

    def __init__(
        self,
        inner: LLMProvider,
        record_path: str | Path,
    ) -> None:
        self.inner = inner
        self.name = f"recording:{inner.name}"
        self.record_path = Path(record_path)
        self.turns: list[dict[str, Any]] = []

    def _record_turn(
        self,
        *,
        messages: list[Message],
        tools: list[dict[str, Any]] | None,
        temperature: float | None,
        max_tokens: int | None,
        response: LLMResponse,
    ) -> None:
        self.turns.append(
            {
                "turn": len(self.turns) + 1,
                "timestamp": utc_now_iso(),
                "request": {
                    "messages": [m.model_dump() for m in messages],
                    "tools": tools or [],
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                },
                "response": response.model_dump(),
            }
        )
        self.save()

    async def generate(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        response = await self.inner.generate(
            messages=messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        self._record_turn(
            messages=messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
            response=response,
        )
        return response

    async def generate_stream(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        on_delta: DeltaCallback | None = None,
        on_reasoning_delta: DeltaCallback | None = None,
    ) -> LLMResponse:
        response = await call_generate_stream(
            self.inner,
            messages=messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
            on_delta=on_delta,
            on_reasoning_delta=on_reasoning_delta,
        )
        self._record_turn(
            messages=messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
            response=response,
        )
        return response

    def save(self) -> Path:
        self.record_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": "1.0",
            "provider": self.inner.name,
            "recorded_at": utc_now_iso(),
            "turns": self.turns,
        }
        tmp_path = self.record_path.with_suffix(self.record_path.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp_path.replace(self.record_path)
        return self.record_path

    async def aclose(self) -> None:
        await self.inner.aclose()


class ReplayLLMProvider(LLMProvider):
    """Offline deterministic LLMProvider that replays turns from a JSON tape or response list."""

    def __init__(
        self,
        tape_path: str | Path | None = None,
        *,
        responses: list[LLMResponse | dict[str, Any]] | None = None,
        name: str = "replay",
        loop_last: bool = False,
        stream_chunk_size: int = 12,
    ) -> None:
        self.name = name
        self.tape_path = Path(tape_path) if tape_path is not None else None
        self.loop_last = loop_last
        self.stream_chunk_size = max(1, stream_chunk_size)
        self._cursor: int = 0
        self.recorded_requests: list[dict[str, Any]] = []

        if responses is not None:
            self._responses = [self._coerce_response(item) for item in responses]
        elif self.tape_path is not None:
            self._responses = self._load_tape(self.tape_path)
        else:
            raise ValueError(
                "ReplayLLMProvider requires either `tape_path` or `responses`."
            )

    @classmethod
    def from_file(
        cls, tape_path: str | Path, *, name: str = "replay", loop_last: bool = False
    ) -> ReplayLLMProvider:
        return cls(tape_path=tape_path, name=name, loop_last=loop_last)

    @staticmethod
    def _coerce_response(item: LLMResponse | dict[str, Any]) -> LLMResponse:
        if isinstance(item, LLMResponse):
            return item
        if isinstance(item, dict):
            if "response" in item and isinstance(item["response"], dict):
                return LLMResponse.model_validate(item["response"])
            return LLMResponse.model_validate(item)
        raise TypeError(f"Unsupported replay item type: {type(item).__name__}")

    @classmethod
    def _load_tape(cls, path: Path) -> list[LLMResponse]:
        if not path.exists():
            raise FileNotFoundError(f"Replay tape not found: {path}")
        raw = json.loads(path.read_text(encoding="utf-8"))

        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, dict):
            for key in ("turns", "responses", "steps", "interactions"):
                if key in raw and isinstance(raw[key], list):
                    items = raw[key]
                    break
            else:
                raise ValueError(
                    f"Replay tape {path} must contain a 'turns' or 'responses' list."
                )
        else:
            raise ValueError(f"Invalid replay tape JSON structure in {path}")

        return [cls._coerce_response(entry) for entry in items]

    @property
    def remaining(self) -> int:
        return max(0, len(self._responses) - self._cursor)

    def reset(self) -> None:
        self._cursor = 0
        self.recorded_requests.clear()

    async def generate(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        self.recorded_requests.append(
            {
                "messages": [m.model_dump() for m in messages],
                "tools": tools or [],
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
        )

        if self._cursor >= len(self._responses):
            if self.loop_last and self._responses:
                return self._responses[-1].model_copy(deep=True)
            raise RuntimeError(
                f"Replay tape exhausted after {self._cursor} turns "
                f"(source={self.tape_path or 'in-memory'})."
            )

        resp = self._responses[self._cursor]
        self._cursor += 1
        return resp.model_copy(deep=True)

    async def generate_stream(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        on_delta: DeltaCallback | None = None,
        on_reasoning_delta: DeltaCallback | None = None,
    ) -> LLMResponse:
        response = await self.generate(
            messages=messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        step = self.stream_chunk_size
        if on_reasoning_delta is not None and response.reasoning:
            for i in range(0, len(response.reasoning), step):
                await emit_delta(on_reasoning_delta, response.reasoning[i : i + step])
        if on_delta is not None and response.content:
            for i in range(0, len(response.content), step):
                await emit_delta(on_delta, response.content[i : i + step])
        return response


__all__ = ["RecordingLLMProvider", "ReplayLLMProvider"]
