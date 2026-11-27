"""Append-only, redacted, thread/coroutine-safe JSONL audit logger."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mini_agent.audit.redactor import redact_data


class AuditLogger:
    """Writes immutable, pre-redacted JSONL audit events outside the agent workspace."""

    def __init__(
        self,
        log_path: str | Path,
        workspace_dir: str | Path | None = None,
    ) -> None:
        self.log_path = Path(log_path)
        if workspace_dir is not None:
            ws_real = Path(os.path.realpath(workspace_dir))
            log_real = Path(os.path.realpath(self.log_path))
            if log_real == ws_real or log_real.is_relative_to(ws_real):
                raise ValueError(
                    f"Audit log path '{self.log_path}' must not reside inside workspace '{workspace_dir}'"
                )

        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def log(
        self,
        event_type: str,
        trace_id: str,
        step: int = 0,
        payload: dict[str, Any] | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Redact and append a single JSONL audit event synchronously (thread-safe)."""
        record: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event_type": event_type,
            "trace_id": trace_id,
            "step": step,
            "payload": payload or {},
        }
        if extra:
            record.update(extra)

        redacted_record = redact_data(record)
        line = json.dumps(redacted_record, ensure_ascii=False, default=str) + "\n"

        with self._lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()

        return redacted_record

    async def alog(
        self,
        event_type: str,
        trace_id: str,
        step: int = 0,
        payload: dict[str, Any] | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Async wrapper around `log` for coroutine callers."""
        return await asyncio.to_thread(
            self.log,
            event_type,
            trace_id,
            step,
            payload,
            **extra,
        )

    def read_events(self, trace_id: str | None = None) -> list[dict[str, Any]]:
        """Read recorded audit events, optionally filtered by `trace_id`."""
        if not self.log_path.exists():
            return []
        events: list[dict[str, Any]] = []
        with self._lock:
            with self.log_path.open("r", encoding="utf-8") as fh:
                for raw_line in fh:
                    raw_line = raw_line.strip()
                    if not raw_line:
                        continue
                    event = json.loads(raw_line)
                    if trace_id is None or event.get("trace_id") == trace_id:
                        events.append(event)
        return events
