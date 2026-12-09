"""模拟交易会话持久化。

会话以 JSON 文件保存在 ``paper_sessions/{id}.json``，写入采用临时文件 +
``os.replace`` 的原子替换，避免进程中断导致文件损坏。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

_SESSION_ID = re.compile(r"^[0-9a-f]{8,32}$")


class SessionStore:
    """会话 JSON 存储。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, session_id: str) -> Path:
        if not _SESSION_ID.fullmatch(session_id or ""):
            raise ValueError(f"非法的会话 ID: {session_id}")
        return self.root / f"{session_id}.json"

    def save(self, data: dict[str, Any]) -> None:
        target = self.path(str(data["id"]))
        temp = target.with_suffix(".json.tmp")
        with temp.open("w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(temp, target)

    def delete(self, session_id: str) -> None:
        self.path(session_id).unlink(missing_ok=True)

    def load(self, session_id: str) -> dict[str, Any] | None:
        path = self.path(session_id)
        if not path.is_file():
            return None
        try:
            with path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def list(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for path in self.root.glob("*.json"):
            if not path.is_file():
                continue
            try:
                with path.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, dict) and data.get("id"):
                items.append(data)
        items.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
        return items
