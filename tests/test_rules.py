"""三家地图解析规则测试（P3）：每种链接形态至少一个正例和一个反例。"""

from __future__ import annotations

import pytest
from astrbot_plugin_ios_shortcuts.rules import (
    ParseContext,
    ResolvedLink,
    ShortLinkError,
    build_default_registry,
)
from astrbot_plugin_ios_shortcuts.rules.amap import AmapRule, parse_amap_url
from astrbot_plugin_ios_shortcuts.rules.baidu import (
    BaiduRule,
    parse_baidu_resolved,
    parse_baidu_url,
)
from astrbot_plugin_ios_shortcuts.rules.qqmap import QqmapRule, parse_qq_url


class FakeResolver:
    def __init__(self, mapping=None):
        self.mapping = mapping or {}
        self.calls: list[str] = []

    async def resolve(self, url: str) -> ResolvedLink:
        self.calls.append(url)
        item = self.mapping.get(url)
        if item is None:
            raise ShortLinkError(f"未配置的测试短链: {url}")
        if isinstance(item, Exception):
            raise item
        if isinstance(item, ResolvedLink):
            return item
        return ResolvedLink(url=item)


def ctx_with(resolver=None) -> ParseContext:
    return ParseContext(resolver=resolver, default_mode="car")


# ---------------- 高德 ----------------


@pytest.mark.asyncio
async def test_amap_marker_uri():
    rule = AmapRule()
    url = "https://uri.amap.com/marker?position=120.149,30.247&name=%E8%A5%BF%E6%B9%96&coordinate=gaode"
    assert rule.match(url)
    intent = await rule.parse(url, ctx_with())
    assert intent is not None
    assert intent.type == "loc" and intent.app == "amap"
    assert intent.name == "西湖"
    assert intent.to.lat == pytest.approx(30.247)
    assert intent.to.lng == pytest.approx(120.149)
    assert intent.to.sys == "gcj02"


@pytest.mark.asyncio
async def test_amap_navigation_uri_route_and_nav():
    rule = AmapRule()
    route_url = (
        "https://uri.amap.com/navigation?from=120.15,30.26,%E8%B5%B7%E7%82%B9"
        "&to=120.149,30.247,%E8%A5%BF%E6%B9%96&mode=walk&coordinate=gaode"
    )
    intent = await rule.parse(route_url, ctx_with())
    assert intent.type == "route"
    assert intent.mode == "walk"
    assert intent.from_.lat == pytest.approx(
        30.26
    ) and intent.from_.lng == pytest.approx(120.15)
    assert intent.to.lat == pytest.approx(30.247) and intent.to.lng == pytest.approx(
        120.149
    )
    assert intent.name == "西湖"

    nav_url = (
        "https://uri.amap.com/navigation?to=120.149,30.247,%E8%A5%BF%E6%B9%96&mode=car"
    )
    nav = await rule.parse(nav_url, ctx_with())
    assert nav.type == "nav"
    assert nav.from_ is None
    assert nav.to.lat == pytest.approx(30.247)


def test_amap_route_uri_alias():
    intent = parse_amap_url(
        "https://uri.amap.com/route?from=120.15,30.26,A&to=120.149,30.247,B", "raw"
    )
    assert intent.type == "route"
    assert intent.to.lat == pytest.approx(30.247)


@pytest.mark.asyncio
async def test_amap_wb_poi_and_short_link():
    rule = AmapRule()
    wb = "https://wb.amap.com/?p=B0FFI206UL,30.247,120.149,%E8%A5%BF%E6%B9%96%E6%99%AF%E5%8C%BA,%E6%9D%AD%E5%B7%9E%E5%B8%82,310000&src=pc_sms_poi"
    intent = await rule.parse(wb, ctx_with())
    assert intent.type == "loc"
    assert intent.name == "西湖景区"
    assert intent.addr == "杭州市"
    assert intent.to.lat == pytest.approx(30.247) and intent.to.lng == pytest.approx(
        120.149
    )

    resolver = FakeResolver({"https://surl.amap.com/abc123": wb})
    short_intent = await rule.parse(
        "快来看 https://surl.amap.com/abc123 这个地方", ctx_with(resolver)
    )
    assert resolver.calls == ["https://surl.amap.com/abc123"]
    assert short_intent.type == "loc" and short_intent.name == "西湖景区"


@pytest.mark.asyncio
async def test_amap_wb_route_share_double_encoded_names():
    rule = AmapRule()
    # 实测结构：r=from_lat,from_lng,name,to_lat,to_lng,name,... 名称被二次编码
    r = (
        "30.26,120.15,%E6%B1%9F%E9%97%A8%E7%AB%99,"
        "30.247,120.149,%E6%B7%B1%E5%9C%B3%E7%AB%99,,0,0,,,,abc,30.25,120.14,%E9%80%94%E5%BE%84"
    )
    url = f"https://wb.amap.com/?r={r}&src=pc_sms_route"
    intent = await rule.parse(url, ctx_with())
    assert intent.type == "route"
    assert intent.name == "深圳站"
    assert intent.from_.lat == pytest.approx(30.26)
    assert intent.to.lat == pytest.approx(30.247)
    assert intent.mode is None


@pytest.mark.asyncio
async def test_amap_callapp_landing_page_ios_poi_and_route():
    """2026 线上实测：surl.amap.com 短链最终落地到 m.amap.com/callAPP（ios/android/mo 参数）。"""
    from urllib.parse import quote

    rule = AmapRule()

    # 1) POI：ios=multiPointShow?q=lat,lng,name,addr,poiid&title=...
    q_val = (
        "35.245233,119.338003,日照天台山旅游区,日照市东港区下元一村南200米,B0FFJ69Z8P,"
    )
    ios_inner = (
        "multiPointShow?sourceApplication=from_wb&dev=0&q="
        + quote(q_val, safe="")
        + "&title="
        + quote("日照天台山旅游区", safe="")
    )
    callapp_poi = (
        "https://m.amap.com/callAPP?ios="
        + quote(ios_inner, safe="")
        + "&src=pc_sms_poi"
    )
    intent = await rule.parse(callapp_poi, ctx_with())
    assert intent is not None and intent.type == "loc" and intent.app == "amap"
    assert intent.name == "日照天台山旅游区"
    assert intent.addr == "日照市东港区下元一村南200米"
    assert intent.to.lat == pytest.approx(35.245233)
    assert intent.to.lng == pytest.approx(119.338003)
    assert intent.to.sys == "gcj02"

    # 2) 路线：ios=path?...&slat=&slon=&sname=&dlat=&dlon=&dname=&t=0
    path_inner = (
        "path?sourceApplication=from_wb&dev=0&slat=22.611853&slon=113.136303&sname="
        + quote("广东江门", safe="")
        + "&dlat=22.555312&dlon=114.159229&dname="
        + quote("广东深圳", safe="")
        + "&t=0"
    )
    callapp_route = "https://m.amap.com/callAPP?ios=" + quote(path_inner, safe="")
    route = await rule.parse(callapp_route, ctx_with())
    assert route is not None and route.type == "route" and route.mode == "car"
    assert route.name == "广东深圳"
    assert route.from_.lat == pytest.approx(
        22.611853
    ) and route.from_.lng == pytest.approx(113.136303)
    assert route.to.lat == pytest.approx(22.555312) and route.to.lng == pytest.approx(
        114.159229
    )
    assert route.from_.sys == "gcj02" and route.to.sys == "gcj02"

    # 3) mo 参数携带 m.amap.com/?p=...
    mo_inner = "http://m.amap.com/?p=B0FF,35.245,119.338,日照,日照市,371100&callapp=0"
    callapp_mo = (
        "https://m.amap.com/callAPP?mo=" + quote(mo_inner, safe="") + "&src=pc_sms_poi"
    )
    mo_intent = await rule.parse(callapp_mo, ctx_with())
    assert mo_intent is not None and mo_intent.type == "loc"
    assert mo_intent.name == "日照" and mo_intent.addr == "日照市"
    assert mo_intent.to.lat == pytest.approx(
        35.245
    ) and mo_intent.to.lng == pytest.approx(119.338)

    # 4) android 参数（action=shorturl&p=...）
    android_inner = (
        "androidamap?action=shorturl&p=B0FFJ69Z8P,35.245233,119.338003,"
        + quote("日照天台山旅游区", safe="")
        + ",日照市东港区,371100&sourceApplication=from_wb"
    )
    callapp_android = "https://m.amap.com/callAPP?android=" + quote(
        android_inner, safe=""
    )
    android_intent = await rule.parse(callapp_android, ctx_with())
    assert android_intent is not None and android_intent.type == "loc"
    assert android_intent.name == "日照天台山旅游区"
    assert android_intent.to.lat == pytest.approx(35.245233)


@pytest.mark.asyncio
async def test_amap_short_link_via_callapp_landing():
    """短链解析跟随 302 到 m.amap.com/callAPP 后仍能还原 Intent。"""
    from urllib.parse import quote

    rule = AmapRule()
    q_val = (
        "35.245233,119.338003,日照天台山旅游区,日照市东港区下元一村南200米,B0FFJ69Z8P,"
    )
    ios_inner = (
        "multiPointShow?sourceApplication=from_wb&dev=0&q="
        + quote(q_val, safe="")
        + "&title="
        + quote("日照天台山旅游区", safe="")
    )
    final_url = (
        "https://m.amap.com/callAPP?ios="
        + quote(ios_inner, safe="")
        + "&src=pc_sms_poi"
    )
    resolver = FakeResolver({"https://surl.amap.com/xZ2znKO3Wl": final_url})
    intent = await rule.parse("https://surl.amap.com/xZ2znKO3Wl", ctx_with(resolver))
    assert intent is not None and intent.type == "loc"
    assert intent.name == "日照天台山旅游区"
    assert intent.to.lat == pytest.approx(35.245233) and intent.to.lng == pytest.approx(
        119.338003
    )
    assert resolver.calls == ["https://surl.amap.com/xZ2znKO3Wl"]


@pytest.mark.asyncio
async def test_amap_text_share_with_and_without_coords():
    rule = AmapRule()
    loc = await rule.parse("高德地图 我在西湖风景名胜区", ctx_with())
    assert loc.type == "loc" and loc.app == "amap"
    assert loc.name == "西湖风景名胜区"
    assert loc.to is None

    nav = await rule.parse("高德地图 导航到灵隐寺 120.149,30.247", ctx_with())
    assert nav.type == "nav"
    assert nav.name == "灵隐寺"
    assert nav.to.lat == pytest.approx(30.247) and nav.to.lng == pytest.approx(120.149)
    assert nav.to.sys == "gcj02"
    assert nav.mode == "car"

    route = await rule.parse(
        "高德地图 路线 从西湖到灵隐寺 120.15,30.26 120.149,30.247 步行", ctx_with()
    )
    assert route.type == "route"
    assert route.mode == "walk"
    assert route.from_.lat == pytest.approx(30.26)
    assert route.to.lng == pytest.approx(120.149)
    assert route.name == "灵隐寺"


@pytest.mark.asyncio
async def test_amap_negative_cases():
    rule = AmapRule()
    assert not rule.match("百度地图 导航 西湖")
    assert not rule.match("随便一段没有地图关键词的文本")
    assert not rule.match("https://example.com/place?lat=30.2&lng=120.1")
    assert await rule.parse("百度地图 导航 西湖", ctx_with()) is None
    # 短链解析失败向上抛出 ShortLinkError
    with pytest.raises(ShortLinkError):
        await rule.parse(
            "https://surl.amap.com/not-configured", ctx_with(FakeResolver())
        )
    # 无法提取任何信息
    assert await rule.parse("高德地图", ctx_with()) is None


# ---------------- 百度 ----------------


@pytest.mark.asyncio
async def test_baidu_marker_and_direction_uri():
    rule = BaiduRule()
    marker = (
        "https://api.map.baidu.com/marker?location=39.915,116.404&title=%E5%A4%A9%E5%AE%89%E9%97%A8"
        "&content=%E5%8C%97%E4%BA%AC%E5%B8%82%E4%B8%9C%E5%9F%8E%E5%8C%BA&output=html&coord_type=bd09ll&src=test"
    )
    intent = await rule.parse(marker, ctx_with())
    assert intent.type == "loc" and intent.app == "baidu"
    assert intent.name == "天安门"
    assert intent.to.lat == pytest.approx(39.915) and intent.to.lng == pytest.approx(
        116.404
    )
    assert intent.to.sys == "bd09"

    direction = (
        "https://api.map.baidu.com/direction?origin=latlng:39.9,116.4|name:%E8%B5%B7%E7%82%B9"
        "&destination=latlng:39.915,116.404|name:%E5%A4%A9%E5%AE%89%E9%97%A8&mode=driving&coord_type=bd09ll&output=html&src=test"
    )
    route = await rule.parse(direction, ctx_with())
    assert route.type == "route" and route.mode == "car"
    assert route.from_.lat == pytest.approx(39.9)
    assert route.to.lat == pytest.approx(39.915)
    assert route.to.sys == "bd09" and route.name == "天安门"


@pytest.mark.asyncio
async def test_baidu_direction_coord_type_and_name_only():
    rule = BaiduRule()
    gcj = "https://api.map.baidu.com/marker?location=30.247,120.149&title=%E8%A5%BF%E6%B9%96&coord_type=gcj02&output=html"
    intent = await rule.parse(gcj, ctx_with())
    assert intent.to.sys == "gcj02"

    only_name = "https://api.map.baidu.com/direction?destination=name:%E5%A4%A9%E5%AE%89%E9%97%A8&mode=walking"
    loc = await rule.parse(only_name, ctx_with())
    assert loc.type == "loc" and loc.name == "天安门" and loc.to is None

    nav = "https://api.map.baidu.com/direction?destination=latlng:39.915,116.404|name:T&mode=walking"
    nav_intent = await rule.parse(nav, ctx_with())
    assert nav_intent.type == "nav" and nav_intent.mode == "walk"


@pytest.mark.asyncio
async def test_baidu_short_link_html_point_parsing():
    rule = BaiduRule()
    final_url = "https://map.baidu.com/mobile/webapp/place/detail/qt=inf&uid=58e1093a709d976817948e8f&shareurl=1"
    html = (
        "<html><head><title>天台山风景区 - 百度地图</title></head><body><script>"
        'var data = {"content":{"name":"天台山风景区","addr":"浙江省台州市天台县","point":{"x":"13284685.93","y":"4172346.77"}}};'
        "</script></body></html>"
    )
    resolver = FakeResolver(
        {"https://j.map.baidu.com/cc/CTw": ResolvedLink(url=final_url, html=html)}
    )
    intent = await rule.parse("https://j.map.baidu.com/cc/CTw", ctx_with(resolver))
    assert intent is not None
    assert intent.app == "baidu" and intent.type == "loc" and intent.to.sys == "bd09"
    assert intent.name == "天台山风景区"
    assert intent.addr == "浙江省台州市天台县"
    assert 34.8 < intent.to.lat < 35.8
    assert 118.5 < intent.to.lng < 120.2


def test_baidu_resolved_without_point_falls_back_to_name():
    resolved = ResolvedLink(
        url="https://map.baidu.com/mobile/webapp/place/detail?uid=xxx",
        html="<title>西湖 - 百度地图</title>",
    )
    intent = parse_baidu_resolved(resolved.url, resolved.html, "raw")
    assert intent.type == "loc" and intent.name == "西湖" and intent.to is None
    # 什么都没有则返回 None
    empty = ResolvedLink(
        url="https://map.baidu.com/mobile/webapp/place/detail?uid=xxx",
        html="<html></html>",
    )
    assert parse_baidu_resolved(empty.url, empty.html, "raw") is None


@pytest.mark.asyncio
async def test_baidu_text_and_negatives():
    rule = BaiduRule()
    loc = await rule.parse("百度地图 导航到天安门", ctx_with())
    assert loc.type == "loc" and loc.app == "baidu" and loc.name == "天安门"
    with_coord = await rule.parse("百度地图 我在西湖 120.149,30.247", ctx_with())
    assert with_coord.type == "loc" and with_coord.to.sys == "bd09"
    assert with_coord.to.lat == pytest.approx(30.247)
    assert not rule.match("高德地图 导航 西湖")
    assert not rule.match("普通文字消息")
    assert await rule.parse("普通文字消息", ctx_with()) is None
    assert parse_baidu_url("https://api.map.baidu.com/marker?title=x", "raw") is None


# ---------------- 腾讯 ----------------


@pytest.mark.asyncio
async def test_qqmap_marker_routeplan_uri():
    rule = QqmapRule()
    marker = (
        "https://apis.map.qq.com/uri/v1/marker?marker=coord:39.892326,116.342763;"
        "title:%E5%86%B0%E6%BF%80%E5%87%8C;addr:%E6%89%8B%E5%B8%95%E5%8F%A3&referer=app"
    )
    intent = await rule.parse(marker, ctx_with())
    assert intent.type == "loc" and intent.app == "qqmap"
    assert intent.name == "冰激凌" and intent.addr == "手帕口"
    assert intent.to.lat == pytest.approx(39.892326) and intent.to.lng == pytest.approx(
        116.342763
    )
    assert intent.to.sys == "gcj02"

    route_url = (
        "https://apis.map.qq.com/uri/v1/routeplan?type=drive&from=%E5%AE%B6&fromcoord=39.98,116.30"
        "&to=%E5%85%AC%E5%8F%B8&tocoord=39.98,116.32&policy=0&referer=app"
    )
    route = await rule.parse(route_url, ctx_with())
    assert route.type == "route" and route.mode == "car"
    assert route.from_.lat == pytest.approx(39.98) and route.to.lng == pytest.approx(
        116.32
    )
    assert route.name == "公司"

    nav_url = "https://apis.map.qq.com/uri/v1/routeplan?type=bus&to=%E5%85%AC%E5%8F%B8&tocoord=39.98,116.32&referer=app&coord_type=1"
    nav = await rule.parse(nav_url, ctx_with())
    assert nav.type == "nav" and nav.mode == "bus"
    assert nav.to.sys == "wgs84"


@pytest.mark.asyncio
async def test_qqmap_short_link_and_geocoder():
    rule = QqmapRule()
    final_url = (
        "https://apis.map.qq.com/uri/v1/marker?marker=coord:38.616013,108.836021;"
        "title:%E4%B8%80%E4%B8%AA%E5%9C%B0%E6%96%B9;addr:;uid:123&referer=pcmap"
    )
    resolver = FakeResolver(
        {"https://mmapgwh.map.qq.com/shortlink/short?l=abc&tempSource=pcMap": final_url}
    )
    intent = await rule.parse(
        "https://mmapgwh.map.qq.com/shortlink/short?l=abc&tempSource=pcMap",
        ctx_with(resolver),
    )
    assert intent.app == "qqmap" and intent.type == "loc"
    assert intent.to.lat == pytest.approx(38.616013)
    assert intent.name == "一个地方"

    geo = "https://apis.map.qq.com/uri/v1/geocoder?coord=40.040452,116.273486;title:%E8%85%BE%E8%AE%AF;addr:%E5%8C%97%E4%BA%AC&referer=app"
    g = parse_qq_url(geo, "raw")
    assert g.type == "loc" and g.name == "腾讯" and g.addr == "北京"
    assert g.to.lat == pytest.approx(40.040452)


@pytest.mark.asyncio
async def test_qqmap_short_link_via_hops_and_mapapi_landing():
    """2026 线上实测：短链经 apis.map.qq.com/uri/v1/marker → tools/poimarker → mapapi.qq.com 落地页。"""
    rule = QqmapRule()
    landing = (
        "https://mapapi.qq.com/web/mapComponents/locationMarker/v/index.html"
        "?marker=coord%3A38.616013%2C108.836021%3Buid%3A&ADTAG=uri-api.pcmap"
    )
    uri_link = (
        "https://apis.map.qq.com/uri/v1/marker?marker=coord:38.616013,108.836021;"
        "title:%E4%B9%8C%E5%AE%A1%E6%97%97%E8%8B%8F%E9%87%8C%E6%A0%BC%E6%B0%94%E7%94%B0;addr:%E4%B9%8C%E5%AE%A1%E6%97%97;uid:&referer=pcmap"
    )
    short = "https://mmapgwh.map.qq.com/shortlink/short?l=abc&tempSource=pcMap"
    resolver = FakeResolver(
        {short: ResolvedLink(url=landing, html="<html></html>", hops=(short, uri_link))}
    )
    intent = await rule.parse(short, ctx_with(resolver))
    assert intent is not None and intent.type == "loc" and intent.app == "qqmap"
    assert intent.name == "乌审旗苏里格气田" and intent.addr == "乌审旗"
    assert intent.to.lat == pytest.approx(38.616013)
    assert intent.to.lng == pytest.approx(108.836021)
    assert intent.to.sys == "gcj02"

    # 即使只有最终 mapapi.qq.com 落地页（无 hops），也能从 marker 参数拿到坐标
    only_landing = await rule.parse(landing, ctx_with())
    assert only_landing is not None and only_landing.type == "loc"
    assert only_landing.to.lat == pytest.approx(38.616013)
    assert only_landing.to.lng == pytest.approx(108.836021)


@pytest.mark.asyncio
async def test_qqmap_text_and_negatives():
    rule = QqmapRule()
    loc = await rule.parse("腾讯地图 路线 从西湖到灵隐寺", ctx_with())
    assert loc.type == "loc" and loc.name == "灵隐寺"
    nav = await rule.parse("腾讯地图 导航 西湖 120.149,30.247", ctx_with())
    assert nav.type == "nav" and nav.to.lat == pytest.approx(30.247)
    # 两个坐标点（即使没有“路线/导航”关键词）→ 路线
    route = await rule.parse(
        "腾讯地图 我要从西湖去灵隐寺 120.15,30.26 120.149,30.247", ctx_with()
    )
    assert route.type == "route" and route.name == "灵隐寺"
    assert route.from_.lat == pytest.approx(30.26)
    assert route.to.lat == pytest.approx(30.247)
    assert not rule.match("百度地图 导航 西湖")
    assert not rule.match("无关文字")
    assert await rule.parse("无关文字", ctx_with()) is None
    assert (
        parse_qq_url(
            "https://apis.map.qq.com/uri/v1/marker?marker=title:only", "raw"
        ).name
        == "only"
    )


# ---------------- 候选判定与域名边界 ----------------


@pytest.mark.parametrize(
    "text",
    [
        "百度一下你就知道",
        "高德地图和百度地图哪个好",
        "腾讯视频会员怎么退",
        "www.baidu.com",
        "高德地图",
        "腾讯地图",
        "百度地图",
        "怎么去学校",
        "导航好用吗",
        "导航到底准不准",
        "导航到天安门",
        "这个区域的路很堵",
        "老城区的路很窄",
        "下班顺路买点菜",
        "我明天前往上海出差",
        "分享的位置我打不开",
        "北京城市道路很堵",
        "这个城市道路很堵",
        "我们市这条路很堵",
        "咱们市新修路",
        "这个地区2号线的地铁很方便",
        "全市1号文件",
        "本市1号政策",
        "杭州市文三路",
        "浙江省杭州市西湖区文三路",
        "地址：什么意思",
        "地址：不详",
        "地址：未知",
        "地址：同上",
        "位置：随便",
        "位置：发错了",
        "坐标：没有",
        "灵隐寺",
        "https://notamap.com/place/1",
        "https://maps.company.com/place/1",
        "https://ditu.company.com/place/1",
    ],
)
def test_brand_keywords_and_non_shares_are_not_candidates(text):
    registry = build_default_registry()
    assert registry.candidates(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "文三路90号3楼",
        "文三路90号3栋",
        "文三路90号A座",
        "文三路90号附近",
        "文三路90号文化大厦",
        "文三路90号文创园",
        "文三路90号文明小区",
        "文化路1号文化大厦",
        "北京市朝阳区建国路88号SOHO现代城",
    ],
)
def test_house_number_positives(text):
    from astrbot_plugin_ios_shortcuts.rules.base import has_share_structure

    assert has_share_structure(text) is True
    assert build_default_registry().pick(text) is not None


@pytest.mark.parametrize(
    "text",
    [
        "我区2号地铁很方便",
        "我区1号",
        "我镇2号地块",
        "我村3号",
        "这个区1号楼很旧",
        "该区1号",
        "该镇2号",
        "本区3号",
        "文三路90号地铁口",
    ],
)
def test_house_number_generic_prefixes_rejected(text):
    registry = build_default_registry()
    assert registry.candidates(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "地址：不夜城",
        "地址：杭州西湖，近地铁",
        "地址：保密",
        "位置：稍等",
    ],
)
def test_label_value_positives(text):
    from astrbot_plugin_ios_shortcuts.rules.base import has_share_structure

    assert has_share_structure(text) is True
    assert build_default_registry().pick(text) is not None


def test_map_domain_boundaries_are_strict():
    from astrbot_plugin_ios_shortcuts.rules.base import is_map_url

    for url in (
        "https://notamap.com/place/1",
        "notamap.com/place/1",
        "https://maps.company.com/place/1",
        "maps.company.com/place/1",
        "https://ditu.company.com/place/1",
        "https://map.company.com/place/1",
        "https://www.baidu.com/",
        "https://notamap.com/?ll=30.247,120.149",
    ):
        assert is_map_url(url) is False, url
    for url in (
        "https://surl.amap.com/abc",
        "surl.amap.com/abc",
        "https://uri.amap.com/marker?position=120.149,30.247",
        "https://ditu.amap.com/place/1",
        "https://j.map.baidu.com/cc/CTw",
        "j.map.baidu.com/cc/CTw",
        "https://maps.apple.com/?q=%E8%A5%BF%E6%B9%96",
        "https://maps.google.com/?q=x",
        "https://ditu.google.cn/?q=x",
        "https://maps.app.goo.gl/abc123",
        "maps.app.goo.gl/abc123",
        "https://gaode.com/place/1",
        "https://www.amapauto.com/place/1",
    ):
        assert is_map_url(url) is True, url
    assert is_map_url("https://notmaps.app.goo.gl/x") is False

    assert not AmapRule().match("https://notamap.com/place/1")
    assert not AmapRule().match("maps.company.com")
    assert not BaiduRule().match("www.baidu.com")
    assert not QqmapRule().match("腾讯视频会员怎么退")


def test_candidates_positive_for_links_and_share_structures():
    registry = build_default_registry()
    assert registry.pick("surl.amap.com/abc123").name == "amap"
    assert registry.pick("高德地图 导航到灵隐寺 120.149,30.247").name == "amap"
    assert registry.pick("百度地图 导航到天安门 116.3975,39.9087").name == "baidu"
    assert registry.pick("腾讯地图 导航到西湖 120.149,30.247").name == "qqmap"
    assert registry.pick("地址：灵隐寺") is not None
    assert registry.pick("目的地：天安门") is not None
    assert registry.pick("地址：杭州市文三路") is not None
    assert registry.pick("杭州市文三路") is None


@pytest.mark.asyncio
async def test_amap_scheme_less_direct_and_short_link_parse():
    rule = AmapRule()
    direct = await rule.parse(
        "uri.amap.com/marker?position=120.149,30.247&name=%E8%A5%BF%E6%B9%96",
        ctx_with(),
    )
    assert direct is not None and direct.type == "loc" and direct.name == "西湖"

    wb = "https://wb.amap.com/?p=B0FFI206UL,30.247,120.149,%E8%A5%BF%E6%B9%96"
    resolver = FakeResolver({"https://surl.amap.com/abc123": wb})
    intent = await rule.parse("surl.amap.com/abc123", ctx_with(resolver))
    assert resolver.calls == ["https://surl.amap.com/abc123"]
    assert intent is not None and intent.name == "西湖"


def test_brand_keywords_not_match_without_share_structure():
    assert not AmapRule().match("高德地图和百度地图哪个好")
    assert not BaiduRule().match("百度一下你就知道")
    assert not QqmapRule().match("腾讯视频会员怎么退")


# ---------------- 注册表集成 ----------------


@pytest.mark.asyncio
async def test_default_registry_picks_rules_by_vendor():
    registry = build_default_registry()
    names = {r.name for r in registry.all()}
    assert {"amap", "baidu", "qqmap"} <= names
    assert (
        registry.pick("https://uri.amap.com/marker?position=120.149,30.247").name
        == "amap"
    )
    assert (
        registry.pick("https://api.map.baidu.com/marker?location=39.9,116.4").name
        == "baidu"
    )
    assert (
        registry.pick(
            "https://apis.map.qq.com/uri/v1/marker?marker=coord:39.9,116.4;title:x"
        ).name
        == "qqmap"
    )
    assert registry.pick("完全无关的消息") is None
    hosts = registry.allowed_short_link_hosts()
    assert (
        "surl.amap.com" in hosts
        and "j.map.baidu.com" in hosts
        and "wb.amap.com" in hosts
    )
