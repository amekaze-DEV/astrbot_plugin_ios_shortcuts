"""高德地图规则：uri.amap.com / wb.amap.com / surl.amap.com 短链 / 分享文本。"""

from __future__ import annotations

from urllib.parse import parse_qs, unquote, urlsplit

from ..core.intent import MODES, Coord, Intent
from .base import (
    ParseContext,
    Rule,
    clean_text,
    extract_urls,
    host_in,
    is_number,
    parse_text_intent,
    q1,
    register_rule,
    to_float,
)

AMAP_SHORT_HOSTS = ("surl.amap.com",)
AMAP_DIRECT_HOSTS = (
    "uri.amap.com",
    "wb.amap.com",
    "www.amap.com",
    "m.amap.com",
    "amap.com",
    "ditu.amap.com",
)
AMAP_KEYWORDS = ("高德地图", "高德", "amap")


def _coord_to_sys(coordinate: str) -> str:
    c = (coordinate or "").lower()
    if c in ("gaode", "gcj02", "amap"):
        return "gcj02"
    if c in ("baidu", "bd09", "bd09ll"):
        return "bd09"
    if c == "wgs84":
        return "wgs84"
    return "gcj02"


def _parse_lnglat_name(value: str) -> tuple[float, float, str] | None:
    """uri.amap.com 参数格式：lng,lat[,name]。返回 (lat, lng, name)。"""
    if not value:
        return None
    parts = value.split(",")
    if len(parts) < 2:
        return None
    lng = to_float(parts[0])
    lat = to_float(parts[1])
    if lat is None or lng is None or not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    name = ",".join(parts[2:]).strip() if len(parts) > 2 else ""
    return lat, lng, name


def _parse_p_param(p: str, raw: str) -> Intent | None:
    """wb.amap.com/?p=poiid,lat,lng,name,addr,postcode → loc。"""
    parts = p.split(",")
    if len(parts) < 3:
        return None
    lat = to_float(parts[1])
    lng = to_float(parts[2])
    if lat is None or lng is None or not (-90 <= lat <= 90 and -180 <= lng <= 180):
        # 极少数情况字段顺序为 lng,lat
        lat2, lng2 = to_float(parts[2]), to_float(parts[1])
        if (
            lat2 is not None
            and lng2 is not None
            and 73 <= lng2 <= 136
            and 3 <= lat2 <= 54
        ):
            lat, lng = lat2, lng2
        else:
            return None
    name = unquote(parts[3]).strip() if len(parts) > 3 and parts[3] else None
    addr = unquote(parts[4]).strip() if len(parts) > 4 and parts[4] else None
    return Intent(
        type="loc",
        app="amap",
        name=name,
        addr=addr,
        to=Coord(lat, lng, "gcj02"),
        raw=raw,
    )


def _parse_r_param(r: str, raw: str) -> Intent | None:
    """wb.amap.com/?r=lat,lng,name,lat,lng,name,... → route/nav。

    r 值在 query 中通常被编码两次：parse_qs 解一次后字段以 ',' 分隔，
    名称里的百分号编码需再 unquote 一次。
    """
    tokens = r.split(",")
    triples: list[tuple[float, float, str]] = []
    i = 0
    while i < len(tokens):
        if is_number(tokens[i]) and i + 1 < len(tokens) and is_number(tokens[i + 1]):
            lat = float(tokens[i])
            lng = float(tokens[i + 1])
            name = ""
            i += 2
            if i < len(tokens) and tokens[i] != "" and not is_number(tokens[i]):
                name = unquote(tokens[i]).strip()
                i += 1
            if -90 <= lat <= 90 and -180 <= lng <= 180:
                triples.append((lat, lng, name))
        else:
            i += 1
    if not triples:
        return None
    if len(triples) >= 2:
        frm = triples[0]
        to = triples[1]
        return Intent(
            type="route",
            app="amap",
            name=to[2] or None,
            to=Coord(to[0], to[1], "gcj02"),
            from_=Coord(frm[0], frm[1], "gcj02"),
            raw=raw,
        )
    to = triples[0]
    return Intent(
        type="nav",
        app="amap",
        name=to[2] or None,
        to=Coord(to[0], to[1], "gcj02"),
        raw=raw,
    )


def parse_amap_url(url: str, raw: str) -> Intent | None:
    """解析高德非短链 URL。"""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path or ""
    query = parse_qs(parts.query, keep_blank_values=True)

    if host == "uri.amap.com":
        if path.startswith("/marker"):
            parsed = _parse_lnglat_name(q1(query, "position") or q1(query, "location"))
            if not parsed:
                return None
            lat, lng, cname = parsed
            name = q1(query, "name") or cname or None
            sys_name = _coord_to_sys(q1(query, "coordinate"))
            return Intent(
                type="loc", app="amap", name=name, to=Coord(lat, lng, sys_name), raw=raw
            )
        if path.startswith(("/navigation", "/route")):
            to_p = _parse_lnglat_name(q1(query, "to"))
            from_p = _parse_lnglat_name(q1(query, "from"))
            mode_raw = q1(query, "mode").lower()
            mode = mode_raw if mode_raw in MODES else None
            sys_name = _coord_to_sys(q1(query, "coordinate"))
            if from_p and to_p:
                return Intent(
                    type="route",
                    app="amap",
                    name=to_p[2] or from_p[2] or None,
                    to=Coord(to_p[0], to_p[1], sys_name),
                    from_=Coord(from_p[0], from_p[1], sys_name),
                    mode=mode,
                    raw=raw,
                )
            if to_p:
                return Intent(
                    type="nav",
                    app="amap",
                    name=to_p[2] or None,
                    to=Coord(to_p[0], to_p[1], sys_name),
                    mode=mode,
                    raw=raw,
                )
            return None
        if path.startswith("/search"):
            kw = q1(query, "keyword") or q1(query, "keywords")
            if kw:
                return Intent(type="loc", app="amap", name=kw.strip() or None, raw=raw)
            return None
        return None

    if host_in(url, AMAP_DIRECT_HOSTS):
        if q1(query, "p"):
            intent = _parse_p_param(q1(query, "p"), raw)
            if intent:
                return intent
        if q1(query, "r"):
            intent = _parse_r_param(q1(query, "r"), raw)
            if intent:
                return intent
        lat = to_float(q1(query, "lat") or q1(query, "latitude"))
        lng = to_float(q1(query, "lng") or q1(query, "lon") or q1(query, "longitude"))
        if lat is not None and lng is not None:
            return Intent(
                type="loc",
                app="amap",
                name=q1(query, "name") or None,
                to=Coord(lat, lng, "gcj02"),
                raw=raw,
            )
        # 地点详情页 /place/xxx 等：尝试 placeId 无坐标 → 仅保留原文交给文本解析
        kw = q1(query, "query") or q1(query, "keyword")
        if kw:
            return Intent(type="loc", app="amap", name=kw.strip(), raw=raw)
    return None


@register_rule
class AmapRule(Rule):
    name = "amap"
    priority = 100
    short_link_hosts = AMAP_SHORT_HOSTS
    direct_hosts = AMAP_DIRECT_HOSTS

    def match(self, text: str) -> bool:
        if not text:
            return False
        for url in extract_urls(text):
            if host_in(url, self.short_link_hosts + self.direct_hosts):
                return True
        return any(k in text for k in AMAP_KEYWORDS)

    async def parse(self, text: str, ctx: ParseContext) -> Intent | None:
        body = clean_text(text)
        if not body:
            return None
        for url in extract_urls(body):
            if host_in(url, self.short_link_hosts):
                resolved = await ctx.resolve(url)
                intent = parse_amap_url(resolved.url, body)
                if intent is None and resolved.html:
                    # 少数短链落地页里带 meta refresh / 坐标文本，交给文本解析兜底
                    intent = parse_text_intent(
                        body,
                        app="amap",
                        sys_name="gcj02",
                        keywords=AMAP_KEYWORDS,
                        default_mode=ctx.default_mode,
                    )
                return intent
            if host_in(url, self.direct_hosts):
                intent = parse_amap_url(url, body)
                if intent is not None:
                    return intent
        # 文本分享（含坐标 / 名称 / 路线语义）
        return parse_text_intent(
            body,
            app="amap",
            sys_name="gcj02",
            keywords=AMAP_KEYWORDS,
            default_mode=ctx.default_mode,
        )
