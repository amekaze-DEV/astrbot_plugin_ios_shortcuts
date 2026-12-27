"""声明式规则：用 JSON 描述正则 → Intent 字段映射，无需写代码即可接入新来源。

配置示例（navigation.declarative_rules，JSON 数组）：
[
  {
    "name": "my_map_share",
    "pattern": "https://map\\\\.example\\\\.com/poi\\\\?lat=(?P<to_lat>-?\\\\d+\\\\.\\\\d+)&lng=(?P<to_lng>-?\\\\d+\\\\.\\\\d+)&name=(?P<name>[^&]+)",
    "app": "amap",
    "type": "loc",
    "sys": "gcj02",
    "mode": "car"
  }
]

可用命名捕获组（只能使用下列名称，避免误用）：
    to_lat, to_lng, from_lat, from_lng, name, addr, mode
"""

from __future__ import annotations

import re
from typing import Any

from ..core.intent import APPS, MODES, SYS_VALUES, Coord, Intent
from .base import ParseContext, Rule

ALLOWED_GROUPS = frozenset(
    {"to_lat", "to_lng", "from_lat", "from_lng", "name", "addr", "mode"}
)
_INTENT_TYPES = ("loc", "route", "nav")


class DeclarativeRule(Rule):
    """配置驱动的简单规则（优先级低于代码规则）。"""

    priority = 300
    declarative = True

    def __init__(self, spec: dict[str, Any]) -> None:
        if not isinstance(spec, dict):
            raise ValueError("声明式规则必须为 JSON 对象")  # noqa: TRY004
        name = str(spec.get("name") or "").strip()
        if not name:
            raise ValueError("声明式规则缺少 name")
        if not re.fullmatch(r"[A-Za-z0-9_\-\u4e00-\u9fff]{1,40}", name):
            raise ValueError(f"声明式规则 name 非法: {name!r}")
        pattern = spec.get("pattern")
        if not isinstance(pattern, str) or not pattern.strip():
            raise ValueError(f"声明式规则 {name} 缺少 pattern")
        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            raise ValueError(
                f"声明式规则 {name} 的 pattern 不是合法正则: {exc}"
            ) from exc
        bad_groups = set(compiled.groupindex) - ALLOWED_GROUPS
        if bad_groups:
            raise ValueError(
                f"声明式规则 {name} 使用了不支持的命名捕获组: {sorted(bad_groups)}（仅允许 {sorted(ALLOWED_GROUPS)}）"
            )
        app = str(spec.get("app", "auto"))
        if app not in APPS:
            raise ValueError(f"声明式规则 {name} 的 app 非法: {app!r}")
        sys_name = str(spec.get("sys", "gcj02"))
        if sys_name not in SYS_VALUES:
            raise ValueError(f"声明式规则 {name} 的 sys 非法: {sys_name!r}")
        intent_type = str(spec.get("type", "loc"))
        if intent_type not in _INTENT_TYPES:
            raise ValueError(f"声明式规则 {name} 的 type 非法: {intent_type!r}")
        mode = spec.get("mode")
        if mode is not None and mode not in MODES:
            raise ValueError(f"声明式规则 {name} 的 mode 非法: {mode!r}")

        self.name = name
        self.pattern = compiled
        self.app = app
        self.sys_name = sys_name
        self.intent_type = intent_type
        self.mode = mode

    def match(self, text: str) -> bool:
        return bool(text and self.pattern.search(text))

    async def parse(self, text: str, ctx: ParseContext) -> Intent | None:
        if not text:
            return None
        m = self.pattern.search(text)
        if not m:
            return None
        gd = {k: v for k, v in m.groupdict().items() if v is not None}
        to = self._coord(gd.get("to_lat"), gd.get("to_lng"))
        from_ = self._coord(gd.get("from_lat"), gd.get("from_lng"))
        name = (gd.get("name") or "").strip() or None
        addr = (gd.get("addr") or "").strip() or None
        mode = gd.get("mode") if gd.get("mode") in MODES else self.mode

        intent_type = self.intent_type
        if intent_type in ("route", "nav") and to is None:
            # 没有坐标的路线/导航降级为标注
            intent_type = "loc"
        if intent_type == "route" and from_ is None:
            intent_type = "nav"
        if intent_type == "loc" and to is None and not (name or addr):
            return None

        intent = Intent(
            type=intent_type,
            app=self.app,
            name=name,
            addr=addr,
            to=to,
            from_=from_,
            mode=mode if intent_type in ("route", "nav") else None,
            raw=text,
        )
        return intent if intent.is_valid() else None

    def _coord(self, lat_s: str | None, lng_s: str | None) -> Coord | None:
        if lat_s is None or lng_s is None:
            return None
        try:
            lat = float(lat_s)
            lng = float(lng_s)
        except ValueError:
            return None
        coord = Coord(lat=lat, lng=lng, sys=self.sys_name)
        return coord if not coord.validate() else None
