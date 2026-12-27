"""快捷指令输入契约文档与三家地图 iOS Deep Link 参考。

供 `/sc contract` 输出，方便用户在 iPhone「快捷指令」App 里搭建捷径：
    捷径接收文本输入 → 取输入文本 → 词典/JSON 解析 → 按 a/app/mode 拼 deep link → 打开 URL。
"""

from __future__ import annotations

from urllib.parse import quote

from .intent import APP_LABELS, MODE_LABELS, TYPE_LABELS, Coord, Intent

_AMAP_T = {"car": 0, "bus": 1, "walk": 2, "ride": 3}
_BAIDU_MODE = {"car": "driving", "walk": "walking", "bus": "transit", "ride": "riding"}
_QQ_TYPE = {"car": "drive", "bus": "bus", "walk": "walk", "ride": "drive"}


def _q(value: str) -> str:
    return quote(value or "", safe="")


def _baidu_coord_type(sys_name: str) -> str:
    return {"bd09": "bd09ll", "gcj02": "gcj02", "wgs84": "wgs84"}.get(
        sys_name, "bd09ll"
    )


def build_deep_links(intent: Intent) -> dict[str, str]:
    """把 Intent 转成三家地图的 iOS App Deep Link（便于验证捷径端写法）。"""
    app = intent.app if intent.app != "auto" else "amap"
    name = intent.name or ""
    addr = intent.addr or ""
    mode = intent.mode or "car"
    to: Coord | None = intent.to
    frm: Coord | None = intent.from_
    links: dict[str, str] = {}

    if app == "amap":
        if to is not None:
            if intent.type == "route" and frm is not None:
                links["amap"] = (
                    "iosamap://path?sourceApplication=astrbot"
                    f"&sid=&slat={frm.lat}&slon={frm.lng}&sname={_q(name)}"
                    f"&did=&dlat={to.lat}&dlon={to.lng}&dname={_q(name)}"
                    f"&dev=0&t={_AMAP_T.get(mode, 0)}"
                )
            elif intent.type == "nav":
                links["amap"] = (
                    "iosamap://navi?sourceApplication=astrbot"
                    f"&poiname={_q(name)}&lat={to.lat}&lon={to.lng}&dev=0&style=2"
                )
            else:
                links["amap"] = (
                    "iosamap://viewMap?sourceApplication=astrbot"
                    f"&poiname={_q(name)}&lat={to.lat}&lon={to.lng}&dev=0"
                )
        else:
            links["amap"] = (
                f"iosamap://poi?sourceApplication=astrbot&keywords={_q(name or addr)}&dev=0"
            )

    elif app == "baidu":
        ct = _baidu_coord_type(to.sys if to else "bd09")
        if to is not None:
            if intent.type == "route" and frm is not None:
                origin = (
                    f"latlng:{frm.lat},{frm.lng}|name:{name}"
                    if not name
                    else f"latlng:{frm.lat},{frm.lng}|name:{frm.lat},{frm.lng}"
                )
                dest = (
                    f"latlng:{to.lat},{to.lng}|name:{name}"
                    if name
                    else f"latlng:{to.lat},{to.lng}"
                )
                links["baidu"] = (
                    "baidumap://map/direction?origin="
                    + _q(origin)
                    + "&destination="
                    + _q(dest)
                    + f"&mode={_BAIDU_MODE.get(mode, 'driving')}&coord_type={ct}&src=astrbot"
                )
            elif intent.type == "nav":
                links["baidu"] = (
                    f"baidumap://map/navi?location={to.lat},{to.lng}"
                    f"&query={_q(name)}&coord_type={ct}&src=astrbot"
                )
            else:
                links["baidu"] = (
                    f"baidumap://map/marker?location={to.lat},{to.lng}"
                    f"&title={_q(name)}&content={_q(addr)}&coord_type={ct}&src=astrbot"
                )
        else:
            links["baidu"] = (
                f"baidumap://map/place/search?query={_q(name or addr)}&src=astrbot"
            )

    elif app == "qqmap":
        if to is not None:
            referer = "astrbot"
            if intent.type == "route" and frm is not None:
                links["qqmap"] = (
                    f"qqmap://map/routeplan?type={_QQ_TYPE.get(mode, 'drive')}"
                    f"&from={_q(name)}&fromcoord={frm.lat},{frm.lng}"
                    f"&to={_q(name)}&tocoord={to.lat},{to.lng}&referer={referer}"
                )
            else:
                links["qqmap"] = (
                    f"qqmap://map/marker?marker=coord:{to.lat},{to.lng};title:{_q(name)};addr:{_q(addr)}"
                    f"&referer={referer}"
                )
        else:
            links["qqmap"] = (
                f"qqmap://map/search?keyword={_q(name or addr)}&referer=astrbot"
            )
    return links


def build_contract_text() -> str:
    """生成面子（/sc contract）的契约说明文本。"""
    return f"""【iOS 快捷指令输入契约 v1】

1) 插件生成的 URL
shortcuts://run-shortcut?name=<捷径名>&input=text&text=<urlencode(JSON)>

2) text 里的 JSON（短键，空字段省略）
{{
  "v": 1,                     // 契约版本
  "a": "loc|route|nav",       // 标注/路线/导航
  "app": "amap|baidu|qqmap|auto",
  "name": "西湖景区",          // 目的地名称（可缺省）
  "addr": "浙江省杭州市…",     // 地址（可缺省）
  "to":   {{"lat": 30.24, "lng": 120.15, "sys": "gcj02"}},
  "from": {{"lat": 30.27, "lng": 120.16, "sys": "gcj02"}},
  "mode": "car|walk|ride|bus",
  "raw": "原始分享文本（截断）"
}}
说明：
- to/from 可能缺省：loc 且无坐标时只有 name/addr → 捷径端用搜索 deep link。
- sys 标记坐标所属坐标系：gcj02(高德/腾讯) / bd09(百度) / wgs84(GPS)。
- 捷径里：接收文本输入 → 解析 JSON → 判断 a/app → 拼接下面 Deep Link → 打开 URL。
- 捷径请在「设置-快捷指令」关闭“运行前询问”（系统弹窗无法绕过）。

3) 三家地图 iOS Deep Link 写法（lat,lng 顺序；注意与部分 Web 参数相反）
- 高德（sys=gcj02）
  标注: iosamap://viewMap?sourceApplication=astrbot&poiname={{name}}&lat={{lat}}&lon={{lng}}&dev=0
  导航: iosamap://navi?sourceApplication=astrbot&poiname={{name}}&lat={{lat}}&lon={{lng}}&dev=0&style=2
  路线: iosamap://path?sourceApplication=astrbot&slat={{flat}}&slon={{flng}}&sname={{from}}&dlat={{lat}}&dlon={{lng}}&dname={{name}}&dev=0&t=0
        （t: 0 驾车 / 1 公交 / 2 步行 / 3 骑行）
  搜索: iosamap://poi?sourceApplication=astrbot&keywords={{name}}&dev=0
- 百度（sys=bd09，Deep Link 用 coord_type=bd09ll/gcj02/wgs84 声明）
  标注: baidumap://map/marker?location={{lat}},{{lng}}&title={{name}}&content={{addr}}&coord_type=bd09ll&src=astrbot
  导航: baidumap://map/navi?location={{lat}},{{lng}}&query={{name}}&coord_type=bd09ll&src=astrbot
  路线: baidumap://map/direction?origin=latlng:{{flat}},{{flng}}|name:{{from}}&destination=latlng:{{lat}},{{lng}}|name:{{name}}&mode=driving&coord_type=bd09ll&src=astrbot
  搜索: baidumap://map/place/search?query={{name}}&src=astrbot
- 腾讯（sys=gcj02）
  标注: qqmap://map/marker?marker=coord:{{lat}},{{lng}};title:{{name}};addr:{{addr}}&referer=astrbot
  路线: qqmap://map/routeplan?type=drive&from={{from}}&fromcoord={{flat}},{{flng}}&to={{name}}&tocoord={{lat}},{{lng}}&referer=astrbot
        （type: drive/bus/walk；定向导航把 fromcoord 留空即可）
  搜索: qqmap://map/search?keyword={{name}}&referer=astrbot

4) 标签对照
   类型: {TYPE_LABELS}
   地图: {APP_LABELS}
   出行: {MODE_LABELS}
""".replace("{{", "{").replace("}}", "}")
