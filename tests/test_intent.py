"""Intent / Coord 模型测试（P3）。"""

from __future__ import annotations

from astrbot_plugin_ios_shortcuts.core.intent import Coord, Intent, display_name


def test_coord_validate_and_round():
    c = Coord(30.247123456, 120.149876543, "gcj02")
    assert c.validate() == []
    d = c.to_dict()
    assert d == {"lat": 30.247123, "lng": 120.149877, "sys": "gcj02"}
    assert Coord.from_dict(d).to_dict() == d
    assert Coord(91, 120).validate()
    assert Coord(30, 181).validate()
    assert Coord(30, 120, "unknown").validate()


def test_intent_validate_rules():
    assert (
        Intent("nav", "amap", "西湖", to=Coord(30.247, 120.149, "gcj02")).validate()
        == []
    )
    # nav/route 有名称或地址时允许无坐标（AI 兜底按名称路线规划）；两者都没有则非法
    assert Intent("nav", "amap", "西湖").validate() == []
    assert Intent("route", "amap", name="x").validate() == []
    assert Intent("route", "baidu", addr="杭州市西湖区").validate() == []
    assert Intent("nav", "amap").validate()
    assert Intent("route", "baidu").validate()
    # loc 允许只有名称或地址（无坐标降级）
    assert Intent("loc", "amap", name="西湖").validate() == []
    assert Intent("loc", "baidu", addr="杭州市西湖区").validate() == []
    # loc 什么都没有则非法
    assert Intent("loc", "amap").validate()
    # 非法枚举
    assert Intent("weather", "amap", name="x").validate()
    assert Intent("loc", "google", name="x").validate()
    assert Intent("route", "amap", to=Coord(30, 120), mode="fly").validate()
    # 坐标系非法
    assert Intent("loc", "amap", to=Coord(30, 120, "mars")).validate()


def test_display_name():
    assert display_name(Intent("loc", "amap", name="西湖")) == "西湖"
    assert display_name(Intent("loc", "amap", addr="杭州市西湖区")) == "杭州市西湖区"
    assert display_name(Intent("loc", "amap")) == "目的地"
    assert display_name(None) == "目的地"
