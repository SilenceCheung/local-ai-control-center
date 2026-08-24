"""Bounded cache for Responses previous_response_id.

Gateway process memory is not enough: Codex resumes a turn after a
gateway-only restart. Persist atomically to data/response_memory.json.
"""

from __future__ import annotations

import json
import os
from collections import OrderedDict
from pathlib import Path
from typing import Any

from backend.core.config import RESPONSE_MEMORY_PATH


class ResponseMemory:
    def __init__(self, max_items: int = 32, path: Path | None = None) -> None:
        self.max_items = max_items
        self.path = path
        self._items: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._load()

    def put(self, response_id: str, payload: dict[str, Any]) -> None:
        if not response_id:
            return
        if response_id in self._items:
            self._items.move_to_end(response_id)
        self._items[response_id] = payload
        while len(self._items) > self.max_items:
            self._items.popitem(last=False)
        self._flush()

    def get(self, response_id: str | None) -> dict[str, Any] | None:
        if not response_id:
            return None
        row = self._items.get(response_id)
        if row is None:
            return None
        self._items.move_to_end(response_id)
        return row

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError):
            return
        items = raw.get("items") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            return
        loaded: OrderedDict[str, dict[str, Any]] = OrderedDict()
        for row in items[-self.max_items:]:
            if not isinstance(row, dict):
                continue
            rid = str(row.get("id") or "").strip()
            payload = row.get("payload")
            if rid and isinstance(payload, dict):
                loaded[rid] = payload
        self._items = loaded

    def _flush(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        blob = {
            "items": [{"id": rid, "payload": payload} for rid, payload in self._items.items()],
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(blob, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)


memory = ResponseMemory(path=RESPONSE_MEMORY_PATH)
