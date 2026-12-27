"""百度地图规则：api.map.baidu.com / map.baidu.com / j.map.baidu.com 短链 / 分享文本。

百度坐标系为 BD-09（bd09ll）；短链落地页内嵌 JSON 的 point(x,y) 为 BD09 墨卡托米，
需经 core.coords.bd09mc_to_bd09ll 换算后再标记 sys="bd09"。
"""

from __future__ import annotations

import html as html_lib
import json
import re
from urllib.parse import parse_qs, urlsplit

from ..core.coords import bd09mc_to_bd09ll
from ..core.intent import Coord, Intent
from .base import (
    ParseContext,
    Rule,
    clean_text,
    extract_urls,
    host_in,
    parse_text_intent,
    q1,
    register_rule,
)

BAIDU_SHORT_HOSTS = ("j.map.baidu.com",)
BAIDU_DIRECT_HOSTS = ("api.map.baidu.com", "map.baidu.com", "wap.map.baidu.com")
BAIDU_KEYWORDS = ("百度地图", "百度", "baidu")

_POINT_RE = re.compile(
    r'"point"\s*:\s*\{\s*"x"\s*:\s*"?(-?\d+(?:\.\d+)?)"?\s*,\s*"y"\s*:\s*"?(-?\d+(?:\.\d+)?)"?'
)
_NAME_JSON_RE = re.compile(r'"name"\s*:\s*"((?:[^"\\]|\\.){1,120})"')
_ADDR_JSON_RE = re.compile(r'"(?:addr|address)"\s*:\s*"((?:[^"\\]|\\.){1,200})"')
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_TITLE_SUFFIX_RE = re.compile(r"\s*[-_|]\s*百度地图.*$")

_BAIDU_MODE_MAP = {
    "driving": "car",
    "car": "car",
    "walking": "walk",
    "walk": "walk",
    "transit": "bus",
    "bus": "bus",
    "riding": "ride",
    "bike": "ride",
}


def _coord_sys(coord_type: str) -> str:
    c = (coord_type or "").lower()
    if c in ("gcj02",):
        return "gcj02"
    if c in ("wgs84",):
        return "wgs84"
    return "bd09"


def _decode_json_string(value: str) -> str:
    try:
        return json.loads(f'"{value}"')
    except Exception:  # noqa: BLE001
        return value


def _split_pair(text: str) -> tuple[float, float] | None:
    m = re.search(r"(-?\d{1,3}\.\d{1,})\s*[,，]\s*(-?\d{1,3}\.\d{1,})", text or "")
    if not m:
        return None
    a, b = float(m.group(1)), float(m.group(2))
    if abs(a) > 60 and abs(b) < 60:
        # 前经度后纬度
        return (b, a)
    return (a, b)


def _parse_latlng_name(value: str) -> tuple[tuple[float, float] | None, str | None]:
    """解析百度 origin/destination：`latlng:34.26,108.95|name:我家` 或 `name:大雁塔`。"""
    if not value:
        return None, None
    coord: tuple[float, float] | None = None
    name: str | None = None
    for seg in value.split("|"):
        seg = seg.strip()
        if not seg:
            continue
        low = seg.lower()
        if low.startswith("latlng:"):
            coord = _split_pair(seg[len("latlng:") :])
        elif low.startswith("name:"):
            name = seg[len("name:") :].strip() or None
        elif coord is None:
            coord = _split_pair(seg)
    return coord, name


def _parse_marker(
    location: str, coord_type: str, raw: str, title: str = "", content: str = ""
) -> Intent | None:
    pair = _split_pair(location)
    if not pair:
        return None
    lat, lng = pair
    ct = (coord_type or "bd09ll").lower()
    if ct == "bd09mc":
        lat, lng = bd09mc_to_bd09ll(lng, lat)  # location 给的是 x,y(米)
        sys_name = "bd09"
    elif ct == "gcj02":
        sys_name = "gcj02"
    elif ct == "wgs84":
        sys_name = "wgs84"
    else:
        sys_name = "bd09"
    return Intent(
        type="loc",
        app="baidu",
        name=(title or "").strip() or None,
        addr=(content or "").strip() or None,
        to=Coord(lat, lng, sys_name),
        raw=raw,
    )


def _parse_direction(
    origin_s: str,
    destination_s: str,
    mode_s: str,
    coord_type: str,
    raw: str,
) -> Intent | None:
    o_coord, o_name = _parse_latlng_name(origin_s)
    d_coord, d_name = _parse_latlng_name(destination_s)
    if d_coord is None and not d_name:
        return None
    mode = _BAIDU_MODE_MAP.get((mode_s or "").lower())
    sys_name = _coord_sys(coord_type)
    if d_coord is None:
        return Intent(type="loc", app="baidu", name=d_name, raw=raw)
    to = Coord(d_coord[0], d_coord[1], sys_name)
    from_ = Coord(o_coord[0], o_coord[1], sys_name) if o_coord else None
    intent_type = "route" if (from_ is not None or o_name) else "nav"
    return Intent(
        type=intent_type,
        app="baidu",
        name=d_name or None,
        to=to,
        from_=from_,
        mode=mode,
        raw=raw,
    )


def parse_baidu_url(url: str, raw: str) -> Intent | None:
    """解析百度非短链 URL（marker / direction / map.baidu.com/dir）。"""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path or ""
    query = parse_qs(parts.query, keep_blank_values=True)

    if host == "api.map.baidu.com":
        if path.startswith(("/marker", "/geocoder")):
            location = q1(query, "location") or q1(query, "coord")
            return _parse_marker(
                location,
                q1(query, "coord_type"),
                raw,
                title=q1(query, "title"),
                content=q1(query, "content"),
            )
        if path.startswith(("/direction", "/route")):
            return _parse_direction(
                q1(query, "origin") or q1(query, "from"),
                q1(query, "destination") or q1(query, "to"),
                q1(query, "mode"),
                q1(query, "coord_type"),
                raw,
            )
        if path.startswith(("/place/search", "/search")):
            kw = q1(query, "query") or q1(query, "keyword")
            if kw:
                return Intent(type="loc", app="baidu", name=kw.strip(), raw=raw)
        return None

    if host_in(url, BAIDU_DIRECT_HOSTS):
        if "/dir" in path or "direction" in path:
            intent = _parse_direction(
                q1(query, "origin") or q1(query, "from"),
                q1(query, "destination") or q1(query, "to"),
                q1(query, "mode"),
                q1(query, "coord_type"),
                raw,
            )
            if intent:
                return intent
        if path.startswith("/marker"):
            intent = _parse_marker(
                q1(query, "location"),
                q1(query, "coord_type"),
                raw,
                title=q1(query, "title"),
                content=q1(query, "content"),
            )
            if intent:
                return intent
    return None


def parse_baidu_resolved(final_url: str, html: str | None, raw: str) -> Intent | None:
    """解析短链跳转后的落地页：优先解析最终 URL，其次从 HTML 内嵌 JSON 提取坐标。"""
    intent = parse_baidu_url(final_url, raw)
    if intent is not None:
        return intent

    page = html or ""
    name: str | None = None
    addr: str | None = None
    lat: float | None = None
    lng: float | None = None

    m_point = _POINT_RE.search(page)
    if m_point:
        x = float(m_point.group(1))
        y = float(m_point.group(2))
        if abs(x) > 1000 or abs(y) > 1000:
            # 墨卡托米坐标 → BD09LL
            lat, lng = bd09mc_to_bd09ll(x, y)
        else:
            lat, lng = y, x

    m_name = _NAME_JSON_RE.search(page)
    if m_name:
        name = _decode_json_string(m_name.group(1)).strip() or None
    if name is None:
        m_title = _TITLE_RE.search(page)
        if m_title:
            title = html_lib.unescape(m_title.group(1)).strip()
            title = _TITLE_SUFFIX_RE.sub("", title).strip()
            name = title or None
    m_addr = _ADDR_JSON_RE.search(page)
    if m_addr:
        addr = _decode_json_string(m_addr.group(1)).strip() or None

    if lat is not None and lng is not None and -90 <= lat <= 90 and -180 <= lng <= 180:
        return Intent(
            type="loc",
            app="baidu",
            name=name,
            addr=addr,
            to=Coord(lat, lng, "bd09"),
            raw=raw,
        )
    if name or addr:
        return Intent(type="loc", app="baidu", name=name, addr=addr, raw=raw)
    return None


@register_rule
class BaiduRule(Rule):
    name = "baidu"
    priority = 100
    short_link_hosts = BAIDU_SHORT_HOSTS
    direct_hosts = BAIDU_DIRECT_HOSTS

    def match(self, text: str) -> bool:
        if not text:
            return False
        for url in extract_urls(text):
            if host_in(url, self.short_link_hosts + self.direct_hosts):
                return True
        return any(k in text for k in BAIDU_KEYWORDS) or "baidu" in text.lower()

    async def parse(self, text: str, ctx: ParseContext) -> Intent | None:
        body = clean_text(text)
        if not body:
            return None
        for url in extract_urls(body):
            if host_in(url, self.short_link_hosts):
                resolved = await ctx.resolve(url)
                intent = parse_baidu_resolved(resolved.url, resolved.html, body)
                if intent is None:
                    for candidate in resolved.hops:
                        intent = parse_baidu_url(candidate, body)
                        if intent is not None:
                            break
                return intent
            if host_in(url, self.direct_hosts):
                intent = parse_baidu_url(url, body)
                if intent is not None:
                    return intent
        return parse_text_intent(
            body,
            app="baidu",
            sys_name="bd09",
            keywords=BAIDU_KEYWORDS,
            default_mode=ctx.default_mode,
        )
