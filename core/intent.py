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
# 默认导航 App 可选值（不再提供 auto：受支持来源按分享 App 分配，其它来源统一走默认 App）
NAV_APPS = ("amap", "baidu", "qqmap")
SYS_VALUES = ("gcj02", "bd09", "wgs84")
MODES = ("car", "walk", "ride", "bus")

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
        # - route/nav 优先使用目的地坐标 to；AI 兜底等场景可仅给 name/addr（按名称路线规划/搜索）
        if self.type == "loc":
            if self.to is None and not (self.name or self.addr):
                errors.append("loc 至少需要 to 或 name/addr 之一")
        elif (
            self.type in ("route", "nav")
            and self.to is None
            and not (self.name or self.addr)
        ):
            errors.append(f"{self.type} 缺少目的地坐标 to 且未提供 name/addr")
        return errors

    def is_valid(self) -> bool:
        return not self.validate()


def display_name(intent: Intent | None, fallback: str = "目的地") -> str:
    """返回用于展示的目的地名称。"""
    if intent is None:
        return fallback
    return (intent.name or intent.addr or fallback).strip() or fallback
