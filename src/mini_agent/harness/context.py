"""Context management: large tool output offloading and observation compaction."""

from __future__ import annotations

import re
from pathlib import Path

from mini_agent.config import ContextConfig
from mini_agent.core.models import Message

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


class ContextManager:
    """Prevents context blow-up by offloading large outputs and folding old observations."""

    def __init__(
        self,
        config: ContextConfig,
        workspace_dir: str | Path = "./workspace",
    ) -> None:
        self.config = config
        self.workspace_dir = Path(workspace_dir)

    def offload_tool_output(
        self,
        step: int,
        tool_name: str,
        content: str,
    ) -> tuple[str, str | None]:
        """Offload tool output exceeding max_tool_output_chars to workspace/.artifacts/.

        Returns:
            (possibly_truncated_content, relative_artifact_path_or_none)
        """
        limit = self.config.max_tool_output_chars
        if len(content) <= limit:
            return content, None

        safe_tool = _SAFE_NAME_RE.sub("_", tool_name).strip("_") or "tool"
        artifacts_dir = self.workspace_dir / ".artifacts"
        artifacts_dir.mkdir(parents=True, exist_ok=True)

        candidate = artifacts_dir / f"step_{step}_{safe_tool}.txt"
        suffix = 1
        while candidate.exists():
            candidate = artifacts_dir / f"step_{step}_{safe_tool}_{suffix}.txt"
            suffix += 1

        candidate.write_text(content, encoding="utf-8")
        rel_path = f".artifacts/{candidate.name}"

        preview_budget = max(200, min(limit // 2, 1200))
        head = content[:preview_budget]
        tail_budget = min(200, max(0, limit - preview_budget - 300))
        tail = content[-tail_budget:] if tail_budget > 0 else ""

        summary = (
            f"[Tool output truncated: {len(content)} chars exceeded limit {limit}. "
            f"Full output saved to `{rel_path}`. Use read_file to inspect specific line ranges.]\n"
            f"--- Preview (start) ---\n{head}\n"
        )
        if tail:
            summary += f"--- Preview (end) ---\n{tail}\n"

        return summary, rel_path

    def compact_messages(
        self, messages: list[Message]
    ) -> tuple[list[Message], bool]:
        """Fold older tool observations when message count exceeds compact_after_messages.

        Preserves leading system/user messages and the most recent `keep_recent_messages`,
        and maintains message roles & tool_call_id pairing so LLM APIs stay schema-valid.
        """
        if len(messages) <= self.config.compact_after_messages:
            return list(messages), False

        # Determine protected prefix (system prompt + initial user prompt)
        prefix_end = 0
        if prefix_end < len(messages) and messages[prefix_end].role == "system":
            prefix_end += 1
        if prefix_end < len(messages) and messages[prefix_end].role == "user":
            prefix_end += 1

        keep_recent = max(1, self.config.keep_recent_messages)
        tail_start = max(prefix_end, len(messages) - keep_recent)
        if tail_start <= prefix_end:
            return list(messages), False

        compacted_list: list[Message] = list(messages[:prefix_end])
        changed = False

        for msg in messages[prefix_end:tail_start]:
            if msg.role == "tool" and not msg.content.startswith("[compacted "):
                orig_len = len(msg.content)
                preview = msg.content[:120].replace("\n", " ").strip()
                folded_content = (
                    f"[compacted tool observation from {msg.name or 'tool'} "
                    f"({orig_len} chars): {preview}...]"
                )
                compacted_list.append(
                    msg.model_copy(update={"content": folded_content})
                )
                changed = True
            else:
                compacted_list.append(msg)

        compacted_list.extend(messages[tail_start:])
        return compacted_list, changed


__all__ = ["ContextManager"]
