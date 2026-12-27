"""腾讯地图规则：apis.map.qq.com URI、map.qq.com 分享链接与短链、分享文本。

腾讯坐标系为 GCJ-02；URI 参数 coord/coord_type=1 表示 GPS(WGS84)。
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

from ..core.intent import Coord, Intent
from .base import (
    ParseContext,
    Rule,
    clean_text,
    extract_urls,
    host_in,
    host_of,
    parse_text_intent,
    q1,
    register_rule,
)

QQ_SHORT_HOSTS = ("mmapgwh.map.qq.com",)
QQ_DIRECT_HOSTS = ("apis.map.qq.com", "map.qq.com", "mapapi.qq.com")
QQ_KEYWORDS = ("腾讯地图", "腾讯", "qqmap")

_PAIR_RE = re.compile(r"(-?\d{1,3}\.\d{1,})\s*,\s*(-?\d{1,3}\.\d{1,})")

_QQ_MODE_MAP = {
    "drive": "car",
    "bus": "bus",
    "walk": "walk",
    "bike": "ride",
    "ride": "ride",
}


def _coord_sys(coord_type: str) -> str:
    return "wgs84" if str(coord_type).strip() == "1" else "gcj02"


def _split_pair(text: str) -> tuple[float, float] | None:
    """返回 (lat, lng)。腾讯参数顺序即 lat,lng。"""
    m = _PAIR_RE.search(text or "")
    if not m:
        return None
    lat, lng = float(m.group(1)), float(m.group(2))
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    return lat, lng


def _parse_marker_attrs(marker: str) -> dict[str, str]:
    """marker=coord:lat,lng;title:xxx;addr:yyy → dict。"""
    attrs: dict[str, str] = {}
    if not marker:
        return attrs
    for seg in marker.split("|")[0].split(";"):
        if ":" in seg:
            key, value = seg.split(":", 1)
            attrs[key.strip()] = value.strip()
    return attrs


def parse_qq_url(url: str, raw: str) -> Intent | None:
    """解析腾讯非短链 URL（apis.map.qq.com/uri/v1/* 或 map.qq.com 页面）。"""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path or ""
    query = parse_qs(parts.query, keep_blank_values=True)

    if host == "apis.map.qq.com":
        if "/marker" in path:
            attrs = _parse_marker_attrs(q1(query, "marker"))
            pair = _split_pair(attrs.get("coord", ""))
            sys_name = _coord_sys(q1(query, "coord_type"))
            if pair:
                return Intent(
                    type="loc",
                    app="qqmap",
                    name=attrs.get("title") or None,
                    addr=attrs.get("addr") or None,
                    to=Coord(pair[0], pair[1], sys_name),
                    raw=raw,
                )
            if attrs.get("title") or attrs.get("addr"):
                return Intent(
                    type="loc",
                    app="qqmap",
                    name=attrs.get("title") or None,
                    addr=attrs.get("addr") or None,
                    raw=raw,
                )
            return None
        if "/routeplan" in path:
            mode = _QQ_MODE_MAP.get(q1(query, "type").lower())
            sys_name = _coord_sys(q1(query, "coord_type"))
            to_pair = _split_pair(q1(query, "tocoord"))
            from_pair = _split_pair(q1(query, "fromcoord"))
            to_name = q1(query, "to").strip() or None
            if to_pair:
                if from_pair:
                    return Intent(
                        type="route",
                        app="qqmap",
                        name=to_name,
                        to=Coord(to_pair[0], to_pair[1], sys_name),
                        from_=Coord(from_pair[0], from_pair[1], sys_name),
                        mode=mode,
                        raw=raw,
                    )
                return Intent(
                    type="nav",
                    app="qqmap",
                    name=to_name,
                    to=Coord(to_pair[0], to_pair[1], sys_name),
                    mode=mode,
                    raw=raw,
                )
            if to_name:
                return Intent(type="loc", app="qqmap", name=to_name, raw=raw)
            return None
        if "/geocoder" in path:
            coord_raw = q1(query, "coord")
            attrs: dict[str, str] = {}
            first = coord_raw.split(";")[0]
            pair = _split_pair(first)
            for seg in coord_raw.split(";")[1:]:
                if ":" in seg:
                    k, v = seg.split(":", 1)
                    attrs[k.strip()] = v.strip()
            sys_name = _coord_sys(q1(query, "coord_type"))
            if pair:
                return Intent(
                    type="loc",
                    app="qqmap",
                    name=attrs.get("title") or None,
                    addr=attrs.get("addr") or None,
                    to=Coord(pair[0], pair[1], sys_name),
                    raw=raw,
                )
            return None
        if "/search" in path:
            kw = q1(query, "keyword") or q1(query, "keywords")
            if kw:
                return Intent(type="loc", app="qqmap", name=kw.strip(), raw=raw)
        return None

    if host_in(url, ("map.qq.com", "mapapi.qq.com")):
        # 腾讯短链最终落地页 mapapi.qq.com/.../index.html?marker=coord:lat,lng;uid:
        marker = q1(query, "marker")
        if marker:
            attrs = _parse_marker_attrs(marker)
            pair = _split_pair(attrs.get("coord", ""))
            if pair:
                return Intent(
                    type="loc",
                    app="qqmap",
                    name=attrs.get("title") or None,
                    addr=attrs.get("addr") or None,
                    to=Coord(pair[0], pair[1], _coord_sys(q1(query, "coord_type"))),
                    raw=raw,
                )
    if host_in(url, ("map.qq.com",)):
        # 分享页/短链之外的可能形式：query 中直接带坐标或 marker
        marker = q1(query, "marker")
        if marker:
            attrs = _parse_marker_attrs(marker)
            pair = _split_pair(attrs.get("coord", ""))
            if pair:
                return Intent(
                    type="loc",
                    app="qqmap",
                    name=attrs.get("title") or None,
                    addr=attrs.get("addr") or None,
                    to=Coord(pair[0], pair[1], _coord_sys(q1(query, "coord_type"))),
                    raw=raw,
                )
        lat = q1(query, "lat") or q1(query, "latitude")
        lng = q1(query, "lng") or q1(query, "lon") or q1(query, "longitude")
        pair = (
            _split_pair(f"{lat},{lng}")
            if lat and lng
            else _split_pair(q1(query, "coord") or q1(query, "location"))
        )
        if pair:
            return Intent(
                type="loc",
                app="qqmap",
                name=q1(query, "title") or q1(query, "name") or None,
                addr=q1(query, "addr") or q1(query, "address") or None,
                to=Coord(pair[0], pair[1], "gcj02"),
                raw=raw,
            )
        kw = q1(query, "keyword") or q1(query, "query")
        if kw:
            return Intent(type="loc", app="qqmap", name=kw.strip(), raw=raw)
    return None


def _is_short_link(url: str) -> bool:
    host = host_of(url)
    if host_in(url, QQ_SHORT_HOSTS):
        return True
    path = urlsplit(url).path or ""
    return host == "map.qq.com" and "shortlink" in path


@register_rule
class QqmapRule(Rule):
    name = "qqmap"
    priority = 100
    short_link_hosts = QQ_SHORT_HOSTS
    direct_hosts = QQ_DIRECT_HOSTS

    def match(self, text: str) -> bool:
        if not text:
            return False
        for url in extract_urls(text):
            if host_in(url, self.short_link_hosts + self.direct_hosts):
                return True
        return any(k in text for k in QQ_KEYWORDS)

    async def parse(self, text: str, ctx: ParseContext) -> Intent | None:
        body = clean_text(text)
        if not body:
            return None
        for url in extract_urls(body):
            if _is_short_link(url):
                resolved = await ctx.resolve(url)
                # 优先解析中间跳转链接（如 apis.map.qq.com/uri/v1/marker?... 含 title/addr），
                # 再解析最终落地页（mapapi.qq.com 可能丢失 title/addr）
                for candidate in (*resolved.hops, resolved.url):
                    intent = parse_qq_url(candidate, body)
                    if intent is not None:
                        return intent
                continue
            if host_in(url, self.direct_hosts):
                intent = parse_qq_url(url, body)
                if intent is not None:
                    return intent
        return parse_text_intent(
            body,
            app="qqmap",
            sys_name="gcj02",
            keywords=QQ_KEYWORDS,
            default_mode=ctx.default_mode,
        )
