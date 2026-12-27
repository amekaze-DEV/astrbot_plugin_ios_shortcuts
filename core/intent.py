"""统一意图 Intent 模型（P0 契约）。

字段：
    type: loc(标注/定位) | route(路线规划) | nav(导航)
    app:  amap | baidu | qqmap | auto
    name/addr: 目的地名称/地址
    to/from: {lat, lng, sys}，sys ∈ gcj02 | bd09 | wgs84
    mode: car | walk | ride | bus
    raw: 原始分享文本/链接（兜底）
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

INTENT_TYPES = ("loc", "route", "nav")
APPS = ("amap", "baidu", "qqmap", "auto")
SYS_VALUES = ("gcj02", "bd09", "wgs84")
MODES = ("car", "walk", "ride", "bus")

PAYLOAD_VERSION = 1

# 坐标转换后的目标坐标系（规则层已经按来源标注，这里只做展示用映射）
APP_LABELS = {
    "amap": "高德地图",
    "baidu": "百度地图",
    "qqmap": "腾讯地图",
    "auto": "自动",
}
TYPE_LABELS = {"loc": "标注", "route": "路线规划", "nav": "导航"}
MODE_LABELS = {"car": "驾车", "walk": "步行", "ride": "骑行", "bus": "公交"}


@dataclass
class Coord:
    """带坐标系标记的经纬度。"""

    lat: float
    lng: float
    sys: str = "gcj02"

    def validate(self) -> list[str]:
        errors: list[str] = []
        if self.sys not in SYS_VALUES:
            errors.append(f"坐标系 sys 非法: {self.sys!r}")
        try:
            lat = float(self.lat)
            lng = float(self.lng)
        except (TypeError, ValueError):
            return [*errors, "经纬度必须为数字"]
        if not (-90.0 <= lat <= 90.0):
            errors.append(f"纬度超出范围: {lat}")
        if not (-180.0 <= lng <= 180.0):
            errors.append(f"经度超出范围: {lng}")
        return errors

    def to_dict(self) -> dict[str, Any]:
        # 与 P3 约定一致：转换/输出结果统一保留 6 位小数
        return {
            "lat": round(float(self.lat), 6),
            "lng": round(float(self.lng), 6),
            "sys": self.sys,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Coord:
        if not isinstance(data, dict):
            raise ValueError("Coord 数据必须为对象")  # noqa: TRY004 - 统一按 ValueError 契约抛给调用方
        return cls(
            lat=float(data["lat"]),
            lng=float(data["lng"]),
            sys=str(data.get("sys", "gcj02")),
        )


@dataclass
class Intent:
    """统一意图。

    `from` 是 Python 保留字，因此字段命名为 `from_`，序列化时输出短键 `from`。
    """

    type: str
    app: str = "auto"
    name: str | None = None
    addr: str | None = None
    to: Coord | None = None
    from_: Coord | None = None
    mode: str | None = None
    raw: str = ""

    def validate(self) -> list[str]:
        errors: list[str] = []
        if self.type not in INTENT_TYPES:
            errors.append(f"type 非法: {self.type!r}（可选 {INTENT_TYPES}）")
        if self.app not in APPS:
            errors.append(f"app 非法: {self.app!r}（可选 {APPS}）")
        if self.mode is not None and self.mode not in MODES:
            errors.append(f"mode 非法: {self.mode!r}（可选 {MODES}）")
        if self.to is not None:
            errors.extend(f"to.{e}" for e in self.to.validate())
        if self.from_ is not None:
            errors.extend(f"from.{e}" for e in self.from_.validate())
        if self.name is not None and not isinstance(self.name, str):
            errors.append("name 必须为字符串")
        if self.addr is not None and not isinstance(self.addr, str):
            errors.append("addr 必须为字符串")
        # 语义约束：
        # - loc 允许只有 name/addr（解析不到坐标时的降级），但至少要有一项
        # - route/nav 必须要有目的地坐标 to
        if self.type == "loc":
            if self.to is None and not (self.name or self.addr):
                errors.append("loc 至少需要 to 或 name/addr 之一")
        elif self.type in ("route", "nav") and self.to is None:
            errors.append(f"{self.type} 缺少目的地坐标 to")
        return errors

    def is_valid(self) -> bool:
        return not self.validate()

    def to_payload(
        self, *, include_raw: bool = True, max_raw: int = 256
    ) -> dict[str, Any]:
        """输出快捷指令短键 JSON（空字段省略，尽量短）。"""
        payload: dict[str, Any] = {"v": PAYLOAD_VERSION, "a": self.type}
        if self.app:
            payload["app"] = self.app
        if self.name:
            payload["name"] = self.name
        if self.addr:
            payload["addr"] = self.addr
        if self.to is not None:
            payload["to"] = self.to.to_dict()
        if self.from_ is not None:
            payload["from"] = self.from_.to_dict()
        if self.mode:
            payload["mode"] = self.mode
        if include_raw and self.raw:
            limit = max(0, int(max_raw))
            payload["raw"] = self.raw[:limit] if limit else ""
            if not limit:
                payload.pop("raw")
        return payload

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> Intent:
        """从短键 JSON 还原 Intent（parse_shortcut_url / 测试用）。"""
        if not isinstance(payload, dict):
            raise ValueError("payload 必须为对象")  # noqa: TRY004 - 统一按 ValueError 契约抛给调用方
        version = payload.get("v", PAYLOAD_VERSION)
        if version != PAYLOAD_VERSION:
            raise ValueError(f"不支持的 payload 版本: {version!r}")
        try:
            intent_type = payload["a"]
        except KeyError as exc:
            raise ValueError("payload 缺少字段 a(type)") from exc
        intent = cls(
            type=str(intent_type),
            app=str(payload.get("app", "auto")),
            name=payload.get("name"),
            addr=payload.get("addr"),
            to=Coord.from_dict(payload["to"]) if payload.get("to") else None,
            from_=Coord.from_dict(payload["from"]) if payload.get("from") else None,
            mode=payload.get("mode"),
            raw=str(payload.get("raw", "") or ""),
        )
        errors = intent.validate()
        if errors:
            raise ValueError("payload 校验失败: " + "; ".join(errors))
        return intent


def display_name(intent: Intent | None, fallback: str = "目的地") -> str:
    """返回用于展示的目的地名称。"""
    if intent is None:
        return fallback
    return (intent.name or intent.addr or fallback).strip() or fallback
