"""快捷指令 URL 契约测试（P2/P3）。"""

from __future__ import annotations

import json
from urllib.parse import parse_qs, quote, unquote, urlsplit

import pytest
from astrbot_plugin_ios_shortcuts.core import contract
from astrbot_plugin_ios_shortcuts.core.intent import Coord, Intent
from astrbot_plugin_ios_shortcuts.core.shortcut_url import (
    build_shortcut_url,
    encode_text,
    parse_payload,
    parse_shortcut_url,
)

from tests.conftest import sample_intent


def test_build_url_contract_shape():
    intent = sample_intent("nav")
    url = build_shortcut_url(intent, "地图 直达")
    parts = urlsplit(url)
    assert parts.scheme == "shortcuts"
    assert parts.netloc == "run-shortcut"
    # 参数顺序固定：name → input=text → text
    raw_query = parts.query
    assert raw_query.startswith("name=")
    assert "&input=text&text=" in raw_query
    # 空格编码为 %20 而非 +
    assert "%20" in raw_query
    assert "+" not in raw_query
    query = parse_qs(raw_query, keep_blank_values=True)
    assert query["name"] == ["地图 直达"]
    assert query["input"] == ["text"]
    assert len(query["text"]) == 1
    # text 为纯 ASCII（ensure_ascii=True）
    text_param = query["text"][0]
    assert text_param.isascii()
    payload = json.loads(text_param)
    assert payload["v"] == 1
    assert payload["a"] == "nav"
    assert payload["app"] == "amap"
    assert payload["to"] == {"lat": 30.247, "lng": 120.149, "sys": "gcj02"}
    assert payload["name"] == "西湖风景名胜区"


def test_url_is_properly_percent_encoded():
    intent = Intent(
        type="nav",
        app="amap",
        name='A&B "quoted" \\slash + plus',
        addr="杭州市西湖区",
        to=Coord(30.247, 120.149, "gcj02"),
        raw='原始 & "分享" + 文本',
    )
    url = build_shortcut_url(intent, "捷径&名")
    assert url.startswith(
        "shortcuts://run-shortcut?name=%E6%8D%B7%E5%BE%84%26%E5%90%8D&input=text&text="
    )
    # URL 中不应出现未编码的空格/引号/中文（仅 scheme 部分外全 ASCII）
    assert url.isascii()
    assert " " not in url
    query = parse_qs(urlsplit(url).query, keep_blank_values=True)
    payload = json.loads(query["text"][0])
    assert payload["name"] == 'A&B "quoted" \\slash + plus'
    assert payload["raw"] == '原始 & "分享" + 文本'


def test_roundtrip_parse_and_payload_from_payload():
    intent = Intent(
        type="route",
        app="baidu",
        name="天安门",
        addr="北京市东城区",
        to=Coord(39.9087, 116.3975, "bd09"),
        from_=Coord(39.9, 116.39, "bd09"),
        mode="walk",
        raw="百度地图 路线 从家到天安门",
    )
    url = build_shortcut_url(intent, "地图直达")
    parsed = parse_shortcut_url(url)
    assert parsed["name"] == "地图直达"
    assert parsed["intent"] == intent
    assert parsed["payload"]["a"] == "route"
    assert parsed["payload"]["from"] == {"lat": 39.9, "lng": 116.39, "sys": "bd09"}
    assert (
        json.loads(unquote(urlsplit(url).query.split("&text=", 1)[1]))
        == parsed["payload"]
    )


def test_build_validation_errors():
    with pytest.raises(ValueError):
        build_shortcut_url(sample_intent(), "   ")
    with pytest.raises(ValueError):
        build_shortcut_url(sample_intent(), "x" * 65)
    with pytest.raises(ValueError):
        build_shortcut_url(Intent("nav", "amap", name="缺少坐标"), "地图直达")
    with pytest.raises(ValueError):
        build_shortcut_url(Intent("weather", "amap", name="x"), "地图直达")


def test_raw_toggle_and_truncation():
    intent = sample_intent()
    intent.raw = "长" * 500
    without_raw = json.loads(
        parse_qs(urlsplit(build_shortcut_url(intent, "x", include_raw=False)).query)[
            "text"
        ][0]
    )
    assert "raw" not in without_raw
    truncated = json.loads(
        parse_qs(
            urlsplit(
                build_shortcut_url(intent, "x", include_raw=True, max_raw=10)
            ).query
        )["text"][0]
    )
    assert truncated["raw"] == "长" * 10


def test_parse_shortcut_url_rejects_bad_inputs():
    with pytest.raises(ValueError):
        parse_shortcut_url("")
    with pytest.raises(ValueError):
        parse_shortcut_url("https://example.com/?name=x")
    with pytest.raises(ValueError):
        parse_shortcut_url("shortcuts://other-shortcut?name=x&input=text&text=%7B%7D")
    with pytest.raises(ValueError):
        parse_shortcut_url("shortcuts://run-shortcut?name=x&input=clipboard")
    with pytest.raises(ValueError):
        parse_shortcut_url("shortcuts://run-shortcut?name=x&input=text")
    with pytest.raises(ValueError):
        parse_shortcut_url(
            "shortcuts://run-shortcut?name=x&input=text&text="
            + quote(json.dumps({"v": 9, "a": "nav"}))
        )
    with pytest.raises(ValueError):
        parse_payload("[1,2,3]")


def test_encode_text_spaces_and_unicode():
    assert encode_text("a b") == "a%20b"
    assert encode_text("地") == "%E5%9C%B0"
    assert encode_text('"') == "%22"


def test_deep_links_and_contract_text():
    nav = sample_intent("nav")
    links = contract.build_deep_links(nav)
    assert links["amap"].startswith("iosamap://navi?")
    assert "lat=30.247" in links["amap"] and "lon=120.149" in links["amap"]

    route = sample_intent("route")
    links = contract.build_deep_links(route)
    assert links["amap"].startswith("iosamap://path?")
    assert "dev=0&t=0" in links["amap"]

    baidu = Intent("nav", "baidu", "天安门", to=Coord(39.9087, 116.3975, "bd09"))
    links = contract.build_deep_links(baidu)
    assert links["baidu"].startswith("baidumap://map/navi?")
    assert "coord_type=bd09ll" in links["baidu"]

    qq = Intent(
        "route",
        "qqmap",
        "公司",
        to=Coord(39.98, 116.32, "gcj02"),
        from_=Coord(39.98, 116.30, "gcj02"),
        mode="bus",
    )
    links = contract.build_deep_links(qq)
    assert links["qqmap"].startswith("qqmap://map/routeplan?type=bus")
    assert "fromcoord=39.98,116.3" in links["qqmap"]

    # 无坐标降级搜索
    no_coord = Intent("loc", "amap", name="西湖")
    assert contract.build_deep_links(no_coord)["amap"].startswith("iosamap://poi?")

    text = contract.build_contract_text()
    assert "shortcuts://run-shortcut" in text
    assert (
        "iosamap://navi" in text
        and "baidumap://map/marker" in text
        and "qqmap://map/marker" in text
    )
    assert '"v": 1' in text
