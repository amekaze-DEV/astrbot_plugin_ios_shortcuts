"""三家地图 iOS 功能 URL（Deep Link）生成测试。"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest
from astrbot_plugin_ios_shortcuts.core import contract
from astrbot_plugin_ios_shortcuts.core.coords import convert
from astrbot_plugin_ios_shortcuts.core.intent import Coord, Intent

from tests.conftest import sample_intent


def _query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query, keep_blank_values=True)


def test_amap_nav_link_matches_official_uri():
    links = contract.build_deep_links(sample_intent("nav"))
    assert set(links) == {"amap", "baidu", "qqmap"}
    url = links["amap"]
    parts = urlsplit(url)
    assert parts.scheme == "iosamap"
    assert parts.netloc == "navi"
    q = _query(url)
    assert q["sourceApplication"] == ["astrbot"]
    assert q["poiname"] == ["西湖风景名胜区"]
    assert q["lat"] == ["30.247"] and q["lon"] == ["120.149"]
    assert q["dev"] == ["0"] and q["style"] == ["2"]
    assert "+" not in url and " " not in url


def test_amap_route_and_loc_and_search_links():
    route = Intent(
        "route",
        "amap",
        name="公司",
        to=Coord(30.247, 120.149, "gcj02"),
        from_=Coord(30.27, 120.16, "gcj02"),
        mode="walk",
    )
    url = contract.build_deep_links(route)["amap"]
    assert url.startswith("iosamap://path?")
    q = _query(url)
    assert q["slat"] == ["30.27"] and q["slon"] == ["120.16"]
    assert q["dlat"] == ["30.247"] and q["dlon"] == ["120.149"]
    assert q["dname"] == ["公司"]
    assert q["dev"] == ["0"] and q["t"] == ["2"]  # 2=步行

    # 路线无起点坐标：slat/slon 留空，高德以“我的位置”为起点
    route_no_from = Intent(
        "route", "amap", name="公司", to=Coord(30.247, 120.149, "gcj02")
    )
    q2 = _query(contract.build_deep_links(route_no_from)["amap"])
    assert q2["slat"] == [""] and q2["slon"] == [""] and q2["t"] == ["0"]

    loc = Intent("loc", "amap", name="西湖", to=Coord(30.247, 120.149, "gcj02"))
    view = contract.build_deep_links(loc)["amap"]
    assert view.startswith("iosamap://viewMap?")
    qv = _query(view)
    assert qv["poiname"] == ["西湖"] and qv["lat"] == ["30.247"]
    assert qv["lon"] == ["120.149"] and qv["dev"] == ["0"]

    # 无坐标降级为官方 iosamap://poi（参数名 name）
    no_coord = Intent("loc", "amap", name="西湖")
    poi = contract.build_deep_links(no_coord)["amap"]
    assert poi.startswith("iosamap://poi?")
    assert _query(poi)["name"] == ["西湖"]


def test_route_links_without_coords_use_name_planning():
    """AI 兜底只提取到名称/地址（无坐标）时，三家都能生成路线规划链接。"""
    intent = Intent("route", "amap", name="西湖", mode="car")
    links = contract.build_deep_links(intent)

    # 高德：dname 承担终点搜索，dlat/dlon 留空
    aq = _query(links["amap"])
    assert links["amap"].startswith("iosamap://path?")
    assert aq["dname"] == ["西湖"] and aq["dlat"] == [""] and aq["dlon"] == [""]
    assert aq["t"] == ["0"]

    # 百度：destination=name:西湖，起点为我的位置
    bq = _query(links["baidu"])
    assert links["baidu"].startswith("baidumap://map/direction?")
    assert bq["destination"] == ["name:西湖"]
    assert bq["origin"] == ["我的位置"]
    assert bq["mode"] == ["driving"] and bq["coord_type"] == ["bd09ll"]

    # 腾讯：routeplan 只带 to 名称（无 tocoord）
    qq = _query(links["qqmap"])
    assert links["qqmap"].startswith("qqmap://map/routeplan?")
    assert qq["to"] == ["西湖"] and "tocoord" not in qq and qq["type"] == ["drive"]

    # 出行方式映射 & 仅 addr 也可生成
    walk = Intent("route", "baidu", name="西湖", mode="walk")
    assert _query(contract.build_deep_links(walk)["baidu"])["mode"] == ["walking"]
    addr_only = Intent("route", "qqmap", addr="杭州市西湖区龙井路1号")
    assert _query(contract.build_deep_links(addr_only)["qqmap"])["to"] == [
        "杭州市西湖区龙井路1号"
    ]


def test_baidu_links_use_bd09_and_official_paths():
    baidu = Intent(
        "nav",
        "baidu",
        name="天安门",
        to=Coord(39.9087, 116.3975, "bd09"),
        mode="car",
    )
    url = contract.build_deep_links(baidu)["baidu"]
    assert url.startswith("baidumap://map/navi?")
    q = _query(url)
    assert q["location"] == ["39.9087,116.3975"]
    assert q["coord_type"] == ["bd09ll"] and q["src"] == ["astrbot"]

    loc = Intent(
        "loc",
        "baidu",
        name="天安门",
        addr="北京市东城区",
        to=Coord(39.9087, 116.3975, "bd09"),
    )
    marker = contract.build_deep_links(loc)["baidu"]
    assert marker.startswith("baidumap://map/marker?")
    qm = _query(marker)
    assert qm["location"] == ["39.9087,116.3975"]
    assert qm["title"] == ["天安门"] and qm["content"] == ["北京市东城区"]

    route = Intent(
        "route",
        "baidu",
        name="公司",
        to=Coord(39.9087, 116.3975, "bd09"),
        from_=Coord(39.9, 116.39, "bd09"),
        mode="walk",
    )
    direction = contract.build_deep_links(route)["baidu"]
    assert direction.startswith("baidumap://map/direction?")
    qd = _query(direction)
    assert qd["origin"] == ["latlng:39.9,116.39"]
    assert qd["destination"] == ["name:公司|latlng:39.9087,116.3975"]
    assert qd["mode"] == ["walking"] and qd["coord_type"] == ["bd09ll"]

    # 路线无起点坐标 → 以“我的位置”为起点
    route_no_from = Intent(
        "route", "baidu", name="公司", to=Coord(39.9087, 116.3975, "bd09")
    )
    qd2 = _query(contract.build_deep_links(route_no_from)["baidu"])
    assert qd2["origin"] == ["我的位置"]

    # 无坐标降级为地点搜索
    search = contract.build_deep_links(Intent("loc", "baidu", name="天安门"))["baidu"]
    assert search.startswith("baidumap://map/place/search?")
    assert _query(search)["query"] == ["天安门"]


def test_qqmap_links_match_official_paths():
    qq = Intent(
        "route",
        "qqmap",
        "公司",
        to=Coord(39.98, 116.32, "gcj02"),
        from_=Coord(39.98, 116.30, "gcj02"),
        mode="bus",
    )
    url = contract.build_deep_links(qq)["qqmap"]
    assert url.startswith("qqmap://map/routeplan?type=bus")
    q = _query(url)
    assert q["fromcoord"] == ["39.98,116.3"]
    assert q["tocoord"] == ["39.98,116.32"]
    assert q["to"] == ["公司"] and q["referer"] == ["astrbot"]

    # 骑行 type=bike；无起点坐标时省略 fromcoord（以当前位置为起点）
    nav = Intent(
        "nav", "qqmap", "西湖", to=Coord(30.247, 120.149, "gcj02"), mode="ride"
    )
    qn = _query(contract.build_deep_links(nav)["qqmap"])
    assert qn["type"] == ["bike"] and "fromcoord" not in qn

    loc = Intent("loc", "qqmap", name="西湖", addr="杭州", to=Coord(30.247, 120.149))
    marker = contract.build_deep_links(loc)["qqmap"]
    assert marker.startswith("qqmap://map/marker?")
    assert _query(marker)["marker"] == ["coord:30.247,120.149;title:西湖;addr:杭州"]

    search = contract.build_deep_links(Intent("loc", "qqmap", name="西湖"))["qqmap"]
    assert search.startswith("qqmap://map/search?")
    assert _query(search)["keyword"] == ["西湖"]


def test_cross_app_links_convert_coordinates():
    # 百度分享（BD-09）→ 高德/腾讯链接需换算成 GCJ-02
    baidu = Intent("nav", "baidu", "天安门", to=Coord(39.9087, 116.3975, "bd09"))
    links = contract.build_deep_links(baidu)
    glat, glng = convert(39.9087, 116.3975, "bd09", "gcj02")
    q = _query(links["amap"])
    assert float(q["lat"][0]) == pytest.approx(glat)
    assert float(q["lon"][0]) == pytest.approx(glng)
    assert _query(links["qqmap"])["tocoord"] == [f"{glat},{glng}"]

    # 高德分享（GCJ-02）→ 百度链接需换算成 BD-09
    amap = Intent("nav", "amap", "西湖", to=Coord(30.247, 120.149, "gcj02"))
    blinks = contract.build_deep_links(amap)
    blat, blng = convert(30.247, 120.149, "gcj02", "bd09")
    assert _query(blinks["baidu"])["location"] == [f"{blat},{blng}"]


def test_baidu_nav_uses_mode_specific_official_endpoints():
    coord = Coord(39.9087, 116.3975, "bd09")
    walk = Intent("nav", "baidu", "天安门", to=coord, mode="walk")
    url = contract.build_deep_links(walk)["baidu"]
    assert url.startswith("baidumap://map/walknavi?")
    qw = _query(url)
    assert qw["destination"] == ["39.9087,116.3975"]
    assert qw["coord_type"] == ["bd09ll"] and qw["src"] == ["astrbot"]

    ride = Intent("nav", "baidu", "天安门", to=coord, mode="ride")
    rurl = contract.build_deep_links(ride)["baidu"]
    assert rurl.startswith("baidumap://map/ridenavi?")
    qr = _query(rurl)
    assert qr["destination"] == ["39.9087,116.3975"]
    assert qr["coord_type"] == ["bd09ll"]

    bus = Intent("nav", "baidu", "天安门", to=coord, mode="bus")
    bus_url = contract.build_deep_links(bus)["baidu"]
    assert bus_url.startswith("baidumap://map/direction?")
    qb = _query(bus_url)
    assert qb["mode"] == ["transit"] and qb["origin"] == ["我的位置"]
    assert qb["destination"] == ["name:天安门|latlng:39.9087,116.3975"]
    assert qb["coord_type"] == ["bd09ll"]


def test_qqmap_nav_type_mapping_by_mode():
    coord = Coord(30.247, 120.149, "gcj02")
    for mode, expected in (
        ("car", "drive"),
        ("bus", "bus"),
        ("walk", "walk"),
        ("ride", "bike"),
    ):
        intent = Intent("nav", "qqmap", "西湖", to=coord, mode=mode)
        url = contract.build_deep_links(intent)["qqmap"]
        assert url.startswith(f"qqmap://map/routeplan?type={expected}")
        q = _query(url)
        # 导航（起点为当前位置）：不带 fromcoord
        assert "fromcoord" not in q
        assert q["tocoord"] == ["30.247,120.149"] and q["to"] == ["西湖"]


def test_primary_and_alt_links_selection():
    nav = sample_intent("nav")
    links = contract.build_deep_links(nav)
    assert contract.primary_deep_link(nav) == links["amap"]
    alts = contract.alt_deep_links(nav)
    assert [name for name, _ in alts] == ["百度地图", "腾讯地图"]
    assert alts[0][1] == links["baidu"]

    baidu = Intent("nav", "baidu", "天安门", to=Coord(39.9087, 116.3975, "bd09"))
    assert (
        contract.primary_deep_link(baidu) == contract.build_deep_links(baidu)["baidu"]
    )
    assert [name for name, _ in contract.alt_deep_links(baidu)] == [
        "高德地图",
        "腾讯地图",
    ]


def test_urls_are_percent_encoded_and_ascii():
    intent = Intent(
        "nav",
        "amap",
        name='A&B "quoted" \\slash + 西湖',
        to=Coord(30.247, 120.149, "gcj02"),
    )
    for url in contract.build_deep_links(intent).values():
        assert url.isascii()
        assert " " not in url and "+" not in url


def test_contract_text_documents_deep_links_not_shortcuts():
    text = contract.build_contract_text()
    assert "shortcuts://" not in text
    for part in (
        "iosamap://navi",
        "iosamap://path",
        "iosamap://viewMap",
        "iosamap://poi",
        "baidumap://map/navi",
        "baidumap://map/walknavi",
        "baidumap://map/ridenavi",
        "baidumap://map/marker",
        "baidumap://map/direction",
        "qqmap://map/routeplan",
        "qqmap://map/marker",
        "qqmap://map/search",
    ):
        assert part in text, f"契约说明缺少: {part}"
