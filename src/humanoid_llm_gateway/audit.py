"""Append-only audit log (interfaces.md ch.1). One JSON object per line."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

REQUIRED_FIELDS = (
    "time", "source", "request_id", "task_id", "tool", "args_received", "args_sent",
    "decision", "reason", "model_id", "tooldefs_hash", "input_tags",
)


class AuditLog:
    def __init__(self, directory: Path, model_id: str):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / f"audit_{time.strftime('%Y%m%d')}.jsonl"
        self.model_id = model_id
        self.tooldefs_hash = ""
        self._lock = threading.Lock()

    def write(self, **entry: Any) -> dict[str, Any]:
        record = {
            "time": time.time(),
            "source": "claude",
            "request_id": None,
            "task_id": None,
            "tool": None,
            "args_received": None,
            "args_sent": None,
            "decision": None,
            "reason": "",
            "model_id": self.model_id,
            "tooldefs_hash": self.tooldefs_hash,
            "input_tags": [],
        }
        record.update(entry)
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock, self.path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        return record
