"""Intent / Coord 模型测试（P3）。"""

from __future__ import annotations

import pytest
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
    # nav/route 必须有 to
    assert Intent("nav", "amap", "西湖").validate()
    assert Intent("route", "amap", name="x").validate()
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


def test_payload_short_keys_and_omission():
    intent = Intent(
        type="route",
        app="qqmap",
        name="西湖",
        addr=None,
        to=Coord(30.247, 120.149, "gcj02"),
        from_=Coord(30.27, 120.16, "gcj02"),
        mode="car",
        raw="腾讯地图 路线",
    )
    payload = intent.to_payload(include_raw=False)
    assert payload == {
        "v": 1,
        "a": "route",
        "app": "qqmap",
        "name": "西湖",
        "to": {"lat": 30.247, "lng": 120.149, "sys": "gcj02"},
        "from": {"lat": 30.27, "lng": 120.16, "sys": "gcj02"},
        "mode": "car",
    }
    assert "addr" not in payload and "raw" not in payload

    payload_raw = intent.to_payload(include_raw=True, max_raw=6)
    assert payload_raw["raw"] == "腾讯地图 路"
    # 短键：v/a/to/from/mode/raw
    assert set(payload_raw) <= {
        "v",
        "a",
        "app",
        "name",
        "addr",
        "to",
        "from",
        "mode",
        "raw",
    }


def test_payload_raw_zero_limit_omits():
    intent = Intent("loc", "amap", name="西湖", raw="原始分享")
    assert "raw" not in intent.to_payload(max_raw=0)
    assert "raw" not in Intent("loc", "amap", name="西湖", raw="").to_payload()


def test_from_payload_roundtrip():
    intent = Intent(
        type="nav",
        app="baidu",
        name="天安门",
        addr="北京市东城区",
        to=Coord(39.9087, 116.3975, "bd09"),
        mode="walk",
        raw="百度地图",
    )
    restored = Intent.from_payload(intent.to_payload())
    assert restored == intent
    with pytest.raises(ValueError):
        Intent.from_payload({"v": 2, "a": "nav"})
    with pytest.raises(ValueError):
        Intent.from_payload({"v": 1, "app": "amap"})
    with pytest.raises(ValueError):
        Intent.from_payload({"v": 1, "a": "nav", "app": "amap"})  # 缺少 to


def test_display_name():
    assert display_name(Intent("loc", "amap", name="西湖")) == "西湖"
    assert display_name(Intent("loc", "amap", addr="杭州市西湖区")) == "杭州市西湖区"
    assert display_name(Intent("loc", "amap")) == "目的地"
    assert display_name(None) == "目的地"
