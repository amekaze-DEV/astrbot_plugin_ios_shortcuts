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
    matches_share_text,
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
    "gaode.com",
    "www.gaode.com",
    "amapauto.com",
    "www.amapauto.com",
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


def _unquote_deep(value: str, times: int = 2) -> str:
    """多次 URL 解码（高德 callAPP 参数存在二次/三次编码）。"""
    s = value or ""
    for _ in range(max(0, times)):
        decoded = unquote(s)
        if decoded == s:
            break
        s = decoded
    return s


def _parse_amap_callapp(query: dict, raw: str) -> Intent | None:
    """解析高德短链最终落地页 m.amap.com/callAPP 的参数（2026 线上实测形态）。

    - ios=multiPointShow?...&q=lat,lng,name,addr,poiid&title=名字 → loc
    - ios=path?...&slat=&slon=&sname=&dlat=&dlon=&dname=&t= → route/nav
    - ios=navi?...&poiname=&lat=&lon= → nav
    - android=androidamap?action=shorturl&p=poiid,lat,lng,name,addr,zip → loc
    - mo / wp = http://m.amap.com/?p=... 或 .../?r=... → loc / route
    """
    ios = q1(query, "ios")
    if ios and "?" in ios:
        action, inner_q = ios.split("?", 1)
        # 某些版本 ios 值后面还拼了 &android=...，截断到 android 之前
        inner_q = inner_q.split("&android=")[0]
        iq = parse_qs(inner_q, keep_blank_values=True)
        action = action.strip()

        def g(key: str) -> str:
            return _unquote_deep(q1(iq, key), 2).strip()

        if action in ("multiPointShow", "marker", "viewMap", "route"):
            parts = g("q").split(",")
            if len(parts) >= 2:
                lat, lng = to_float(parts[0]), to_float(parts[1])
                if (
                    lat is not None
                    and lng is not None
                    and -90 <= lat <= 90
                    and -180 <= lng <= 180
                ):
                    name = g("title") or (
                        parts[2] if len(parts) > 2 and parts[2] else None
                    )
                    addr = parts[3] if len(parts) > 3 and parts[3] else None
                    return Intent(
                        type="loc",
                        app="amap",
                        name=name or None,
                        addr=addr or None,
                        to=Coord(lat, lng, "gcj02"),
                        raw=raw,
                    )
        elif action == "path":
            slat, slon = to_float(g("slat")), to_float(g("slon"))
            dlat, dlon = to_float(g("dlat")), to_float(g("dlon"))
            if dlat is not None and dlon is not None:
                from_ = (
                    Coord(slat, slon, "gcj02")
                    if slat is not None and slon is not None
                    else None
                )
                mode = {"0": "car", "1": "bus", "2": "walk", "3": "ride"}.get(g("t"))
                return Intent(
                    type="route" if from_ is not None else "nav",
                    app="amap",
                    name=g("dname") or None,
                    addr=g("daddr") or None,
                    to=Coord(dlat, dlon, "gcj02"),
                    from_=from_,
                    mode=mode,
                    raw=raw,
                )
        elif action == "navi":
            lat, lng = to_float(g("lat")), to_float(g("lon"))
            if lat is not None and lng is not None:
                return Intent(
                    type="nav",
                    app="amap",
                    name=g("poiname") or None,
                    to=Coord(lat, lng, "gcj02"),
                    raw=raw,
                )

    android = q1(query, "android")
    if android and "p=" in android:
        p_val = android.split("p=", 1)[1].split("&", 1)[0]
        intent = _parse_p_param(_unquote_deep(p_val, 3), raw)
        if intent:
            return intent

    for key in ("mo", "wp"):
        inner = q1(query, key)
        if not inner:
            continue
        inner = _unquote_deep(inner, 2)
        iq = parse_qs(urlsplit(inner).query, keep_blank_values=True)
        if q1(iq, "p"):
            intent = _parse_p_param(_unquote_deep(q1(iq, "p"), 2), raw)
            if intent:
                return intent
        if q1(iq, "r"):
            intent = _parse_r_param(_unquote_deep(q1(iq, "r"), 1), raw)
            if intent:
                return intent
    return None


def parse_amap_url(url: str, raw: str) -> Intent | None:
    """解析高德非短链 URL。"""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path or ""
    query = parse_qs(parts.query, keep_blank_values=True)

    # 短链最终落地页（m.amap.com/callAPP?...）或携带 ios/android/mo 参数的链接
    if host == "m.amap.com" or q1(query, "ios") or q1(query, "android"):
        intent = _parse_amap_callapp(query, raw)
        if intent is not None:
            return intent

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
        return matches_share_text(
            text,
            hosts=self.short_link_hosts + self.direct_hosts,
            keywords=AMAP_KEYWORDS,
        )

    async def parse(self, text: str, ctx: ParseContext) -> Intent | None:
        body = clean_text(text)
        if not body:
            return None
        for url in extract_urls(body):
            if host_in(url, self.short_link_hosts):
                resolved = await ctx.resolve(url)
                intent = parse_amap_url(resolved.url, body)
                if intent is None:
                    # 回退解析中间跳转链接（例如 wb.amap.com/?p=... 或 /?r=...）
                    for candidate in resolved.hops:
                        intent = parse_amap_url(candidate, body)
                        if intent is not None:
                            break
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
