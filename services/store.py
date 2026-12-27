"""持久化层：JSON 文件存储（读写加锁 + 原子替换 + 损坏自愈）。"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any


class JsonStore:
    """基于 JSON 文件的轻量持久化，落盘位置为 AstrBot 插件数据目录。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = asyncio.Lock()

    def _load_sync(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            raw = self.path.read_text(encoding="utf-8")
            if not raw.strip():
                return {}
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("根节点必须为对象")  # noqa: TRY004
            return data
        except Exception:  # noqa: BLE001
            # 文件损坏：备份后重新初始化，避免插件无法启动
            try:
                backup = self.path.with_name(
                    f"{self.path.name}.corrupt.{int(time.time())}"
                )
                self.path.replace(backup)
            except OSError:
                pass
            return {}

    def _save_sync(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.path)

    async def load(self) -> dict[str, Any]:
        async with self._lock:
            return await asyncio.to_thread(self._load_sync)

    async def save(self, data: dict[str, Any]) -> None:
        async with self._lock:
            await asyncio.to_thread(self._save_sync, data)
