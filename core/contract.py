"""三家地图 iOS App 功能 URL（Deep Link / URL Scheme）生成与参考。

按各家官方 iOS URI 文档实现（高德 iosamap://、百度 baidumap://、腾讯 qqmap://）：
把分享解析得到的 Intent 转换为对应地图 App 可直接执行的 URL：
    nav   → iosamap://navi / baidumap://map/navi / qqmap://map/routeplan
    route → iosamap://path / baidumap://map/direction / qqmap://map/routeplan
    loc   → iosamap://viewMap / baidumap://map/marker / qqmap://map/marker
    无坐标 → iosamap://poi / baidumap://map/place/search / qqmap://map/search（关键词搜索）

坐标约定：
    - 高德 / 腾讯使用 GCJ-02（高德 dev=0 表示坐标已加密，无需国测加密）；
    - 百度使用 BD-09，链接里传 coord_type=bd09ll；
    - 跨 App 生成链接时用 core.coords.convert 换算到目标 App 的坐标系。
"""

from __future__ import annotations

from urllib.parse import quote

from . import coords
from .intent import APP_LABELS, MODE_LABELS, TYPE_LABELS, Coord, Intent

# 生成与展示顺序；Intent.app 为 auto 时回退到 amap
APP_ORDER = ("amap", "baidu", "qqmap")
# sourceApplication / src / referer：第三方调用来源标识（各家文档均要求填写）
SOURCE_APP = "astrbot"

_AMAP_T = {"car": 0, "bus": 1, "walk": 2, "ride": 3}
_BAIDU_MODE = {"car": "driving", "walk": "walking", "bus": "transit", "ride": "riding"}
_QQ_TYPE = {"car": "drive", "bus": "bus", "walk": "walk", "ride": "bike"}
_TARGET_SYS = {"amap": "gcj02", "qqmap": "gcj02", "baidu": "bd09"}


def _q(value: str) -> str:
    return quote(value or "", safe="")


def resolve_primary_app(intent: Intent) -> str:
    """分享来源对应的地图 App；auto 或未知值回退到高德。"""
    return intent.app if intent.app in APP_ORDER else "amap"


def _conv(coord: Coord | None, target_sys: str) -> tuple[float, float] | None:
    """把坐标换算到目标 App 的坐标系；坐标为 None 返回 None。"""
    if coord is None:
        return None
    try:
        return coords.convert(float(coord.lat), float(coord.lng), coord.sys, target_sys)
    except ValueError:
        # 坐标体系异常时保留原值（Intent.validate 已保证 sys 合法，这里仅兜底）
        return round(float(coord.lat), 6), round(float(coord.lng), 6)


def _build_amap(
    intent: Intent, to: tuple[float, float] | None, frm: tuple[float, float] | None
) -> str:
    name = intent.name or ""
    keyword = name or intent.addr or ""
    mode = intent.mode or "car"
    if intent.type == "route":
        # 官方文档：起点坐标为空时以“我的位置”为起点；终点坐标为空时按 dname 搜索规划
        return (
            f"iosamap://path?sourceApplication={SOURCE_APP}&sid="
            f"&slat={frm[0] if frm else ''}&slon={frm[1] if frm else ''}&sname="
            f"&did=&dlat={to[0] if to else ''}&dlon={to[1] if to else ''}"
            f"&dname={_q(name)}&dev=0&t={_AMAP_T.get(mode, 0)}"
        )
    if to is None:
        # 无坐标降级为关键词搜索（官方 iosamap://poi，参数名为 name）
        return f"iosamap://poi?sourceApplication={SOURCE_APP}&name={_q(keyword)}&dev=0"
    if intent.type == "nav":
        return (
            f"iosamap://navi?sourceApplication={SOURCE_APP}&poiname={_q(name)}"
            f"&lat={to[0]}&lon={to[1]}&dev=0&style=2"
        )
    return (
        f"iosamap://viewMap?sourceApplication={SOURCE_APP}&poiname={_q(name)}"
        f"&lat={to[0]}&lon={to[1]}&dev=0"
    )


def _build_baidu(
    intent: Intent, to: tuple[float, float] | None, frm: tuple[float, float] | None
) -> str:
    name = intent.name or ""
    addr = intent.addr or ""
    keyword = name or addr
    mode = intent.mode or "car"
    # 坐标已由 _conv 换算为 BD-09 经纬度
    if intent.type == "route":
        if to is not None:
            dest = (
                f"name:{name}|latlng:{to[0]},{to[1]}"
                if name
                else f"latlng:{to[0]},{to[1]}"
            )
        else:
            # 无终点坐标（如 AI 兜底仅提取到名称/地址）：按名称做路线规划
            dest = f"name:{keyword}"
        origin = f"latlng:{frm[0]},{frm[1]}" if frm is not None else "我的位置"
        return (
            f"baidumap://map/direction?origin={_q(origin)}"
            f"&destination={_q(dest)}&mode={_BAIDU_MODE.get(mode, 'driving')}"
            f"&coord_type=bd09ll&src={SOURCE_APP}"
        )
    if to is None:
        return f"baidumap://map/place/search?query={_q(keyword)}&src={SOURCE_APP}"
    if intent.type == "nav":
        # 百度 iOS 官方指南按出行方式拆分导航入口：驾车 navi / 步行 walknavi / 骑行 ridenavi
        if mode == "walk":
            return (
                f"baidumap://map/walknavi?destination={to[0]},{to[1]}"
                f"&coord_type=bd09ll&src={SOURCE_APP}"
            )
        if mode == "ride":
            return (
                f"baidumap://map/ridenavi?destination={to[0]},{to[1]}"
                f"&coord_type=bd09ll&src={SOURCE_APP}"
            )
        if mode == "bus":
            # 公交无独立导航入口：走官方路线规划 direction（mode=transit），起点为我的位置
            dest = (
                f"name:{name}|latlng:{to[0]},{to[1]}"
                if name
                else f"latlng:{to[0]},{to[1]}"
            )
            return (
                f"baidumap://map/direction?origin={_q('我的位置')}"
                f"&destination={_q(dest)}&mode=transit&coord_type=bd09ll&src={SOURCE_APP}"
            )
        return (
            f"baidumap://map/navi?location={to[0]},{to[1]}"
            f"&coord_type=bd09ll&type=BLK&src={SOURCE_APP}"
        )
    return (
        f"baidumap://map/marker?location={to[0]},{to[1]}&title={_q(name)}"
        f"&content={_q(addr)}&coord_type=bd09ll&src={SOURCE_APP}"
    )


def _build_qqmap(
    intent: Intent, to: tuple[float, float] | None, frm: tuple[float, float] | None
) -> str:
    name = intent.name or ""
    addr = intent.addr or ""
    keyword = name or addr
    mode = intent.mode or "car"
    if intent.type in ("route", "nav"):
        parts = [f"qqmap://map/routeplan?type={_QQ_TYPE.get(mode, 'drive')}"]
        if frm is not None:
            # 起点坐标缺省时腾讯地图以“我的位置”为起点
            parts.append("from=")
            parts.append(f"fromcoord={frm[0]},{frm[1]}")
        if keyword:
            parts.append(f"to={_q(keyword)}")
        if to is not None:
            parts.append(f"tocoord={to[0]},{to[1]}")
        parts.append(f"referer={SOURCE_APP}")
        return "&".join(parts)
    if to is None:
        return f"qqmap://map/search?keyword={_q(keyword)}&referer={SOURCE_APP}"
    return (
        f"qqmap://map/marker?marker=coord:{to[0]},{to[1]};title:{_q(name)};addr:{_q(addr)}"
        f"&referer={SOURCE_APP}"
    )


def build_deep_links(intent: Intent) -> dict[str, str]:
    """把 Intent 转成三家地图的 iOS App 功能 URL（坐标为各 App 原生坐标系）。"""
    links: dict[str, str] = {}
    for app in APP_ORDER:
        sys_name = _TARGET_SYS[app]
        to = _conv(intent.to, sys_name)
        frm = _conv(intent.from_, sys_name)
        if app == "amap":
            links[app] = _build_amap(intent, to, frm)
        elif app == "baidu":
            links[app] = _build_baidu(intent, to, frm)
        else:
            links[app] = _build_qqmap(intent, to, frm)
    return links


def primary_deep_link(intent: Intent) -> str:
    """返回分享来源 App 对应的 iOS 功能 URL（主链接）。"""
    links = build_deep_links(intent)
    return links[resolve_primary_app(intent)]


def alt_deep_links(intent: Intent) -> list[tuple[str, str]]:
    """返回其他两家地图 App 的链接 [(App 中文名, url)]，供邮件作为备选。"""
    links = build_deep_links(intent)
    primary = resolve_primary_app(intent)
    return [
        (APP_LABELS.get(app, app), links[app]) for app in APP_ORDER if app != primary
    ]


def build_contract_text() -> str:
    """生成 /sc contract 输出：三家地图 iOS App 功能 URL（URL Scheme）说明。"""
    return f"""【iOS 地图 App 功能 URL（URL Scheme）说明】

插件把地图分享解析为统一 Intent，再生成对应地图 App 可直接执行的 iOS URL：
在 iPhone 邮件里点击链接即可打开对应地图 App 并导航 / 查看路线 / 标注 / 搜索；
默认给出「分享来源 App」的链接，并附另外两家 App 的链接作为备选。

1) 高德地图（iOS Scheme: iosamap，坐标 GCJ-02，dev=0 表示坐标已加密无需再偏移）
   导航: iosamap://navi?sourceApplication={SOURCE_APP}&poiname={{name}}&lat={{lat}}&lon={{lng}}&dev=0&style=2
   路线: iosamap://path?sourceApplication={SOURCE_APP}&sid=&slat={{flat}}&slon={{flng}}&sname=&did=&dlat={{lat}}&dlon={{lng}}&dname={{name}}&dev=0&t=0
         （t: 0 驾车 / 1 公交 / 2 步行 / 3 骑行；起点坐标为空时以“我的位置”为起点）
   标注: iosamap://viewMap?sourceApplication={SOURCE_APP}&poiname={{name}}&lat={{lat}}&lon={{lng}}&dev=0
   搜索: iosamap://poi?sourceApplication={SOURCE_APP}&name={{name}}&dev=0

2) 百度地图（iOS Scheme: baidumap，本插件统一换算为 BD-09 并传 coord_type=bd09ll）
   导航（驾车）: baidumap://map/navi?location={{lat}},{{lng}}&coord_type=bd09ll&type=BLK&src={SOURCE_APP}
   导航（步行）: baidumap://map/walknavi?destination={{lat}},{{lng}}&coord_type=bd09ll&src={SOURCE_APP}
   导航（骑行）: baidumap://map/ridenavi?destination={{lat}},{{lng}}&coord_type=bd09ll&src={SOURCE_APP}
   导航（公交）: baidumap://map/direction?origin=我的位置&destination={{name:终点|latlng:lat,lng}}&mode=transit&coord_type=bd09ll&src={SOURCE_APP}
   路线: baidumap://map/direction?origin={{latlng:lat,lng 或 我的位置}}&destination={{name:终点|latlng:lat,lng}}&mode=driving&coord_type=bd09ll&src={SOURCE_APP}
         （mode: driving 驾车 / walking 步行 / transit 公交 / riding 骑行）
   标注: baidumap://map/marker?location={{lat}},{{lng}}&title={{name}}&content={{addr}}&coord_type=bd09ll&src={SOURCE_APP}
   搜索: baidumap://map/place/search?query={{name}}&src={SOURCE_APP}

3) 腾讯地图（iOS Scheme: qqmap，坐标 GCJ-02）
   路线/导航: qqmap://map/routeplan?type=drive&from=&fromcoord={{flat}},{{flng}}&to={{name}}&tocoord={{lat}},{{lng}}&referer={SOURCE_APP}
         （type: drive 驾车 / bus 公交 / walk 步行 / bike 骑行；fromcoord 缺省以“我的位置”为起点）
   标注: qqmap://map/marker?marker=coord:{{lat}},{{lng}};title:{{name}};addr:{{addr}}&referer={SOURCE_APP}
   搜索: qqmap://map/search?keyword={{name}}&referer={SOURCE_APP}

4) 标签对照
   类型: {TYPE_LABELS}
   地图: {APP_LABELS}
   出行: {MODE_LABELS}

说明：
- 坐标统一以 (lat,lng) 顺序输出；高德/腾讯用 GCJ-02，百度用 BD-09，插件会自动换算后再拼 URL。
- 若邮件客户端不支持直接点击自定义 scheme 链接，可复制 URL 到 Safari 打开（会跳转对应地图 App）。
- 邮件正文仅含「导航到」+ 分享来源 App 的链接；如需其他地图 App 的链接，可用 /sc parse 或管理台解析预览查看；无坐标的分享会降级为关键词搜索链接。
"""
