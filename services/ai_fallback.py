"""AI 兜底解析：非受支持来源的地图分享 / 地址文本 → 目的地信息。

触发场景：消息不是高德 / 百度 / 腾讯地图（受支持应用）的分享，或内置规则解析失败，
且内容看起来像分享链接 / 导航 / 地址（如 Apple 地图、Google 地图链接、地址文本等）。
由当前对话模型（AstrBot LLM Provider）提取目的地 name/address/坐标/出行方式，
导航模块再按 ``navigation.default_app``（默认高德）生成对应 App 的「路线规划」深链。
"""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from ..core.intent import MODES, SYS_VALUES
from ..core.redact import redact_text

# 发起 LLM 调用的回调：(system_prompt, user_prompt, umo) -> 模型输出文本
LLMCall = Callable[[str, str, str | None], Awaitable[str]]

AI_RULE_NAME = "ai"
AI_TIMEOUT_SECONDS = 20.0

SYSTEM_PROMPT = """你是 CarPlay 助手的地图位置解析器。用户会发来一条地图分享链接或地址文本（可能来自 Apple 地图、Google 地图等其它地图 App，或普通地址/位置分享）。请提取其中的导航目的地，并只输出一个 JSON 对象（不要输出 Markdown 代码块、解释或多余文字），字段如下：
{"is_location": true|false, "name": "地点名称或null", "address": "详细地址或null", "lat": 数字或null, "lng": 数字或null, "coord_sys": "wgs84"|"gcj02"|"bd09"|null, "mode": "car"|"walk"|"ride"|"bus"|null}

要求：
1. 只有当内容确实包含地理位置 / 导航目的地时 is_location 才为 true；普通聊天、新闻链接、与位置无关的链接必须返回 is_location=false。
2. name 与 address 至少填写一个；尽量保留原文中的中文名称与地址，不要臆造。
3. 只有文本或链接参数中明确出现经纬度时才填写 lat/lng，禁止猜测坐标；Google / Apple 地图坐标通常为 wgs84，国内地图常见 gcj02 或 bd09，不确定时填 wgs84。
4. 只有能看出出行方式（驾车 / 步行 / 骑行 / 公交）时才填 mode，否则填 null。
5. 链接中的参数（如 q、query、ll、daddr、destination、address、name 等）可用于提取目的地。"""

_MODE_MAP = {
    "car": "car",
    "drive": "car",
    "driving": "car",
    "驾车": "car",
    "开车": "car",
    "自驾": "car",
    "walk": "walk",
    "walking": "walk",
    "步行": "walk",
    "ride": "ride",
    "bike": "ride",
    "biking": "ride",
    "riding": "ride",
    "骑行": "ride",
    "骑车": "ride",
    "bus": "bus",
    "transit": "bus",
    "公交": "bus",
    "地铁": "bus",
    "乘车": "bus",
}

_SYS_MAP = {
    "gcj02": "gcj02",
    "gcj-02": "gcj02",
    "amap": "gcj02",
    "gaode": "gcj02",
    "bd09": "bd09",
    "bd09ll": "bd09",
    "baidu": "bd09",
    "wgs84": "wgs84",
    "wgs-84": "wgs84",
    "gps": "wgs84",
}


@dataclass
class AiLocation:
    """AI 从非受支持分享/地址文本中提取出的目的地。"""

    name: str | None = None
    addr: str | None = None
    lat: float | None = None
    lng: float | None = None
    sys: str = "wgs84"
    mode: str | None = None


def _extract_json(text: str) -> dict | None:
    raw = (text or "").strip()
    if not raw:
        return None
    # 兼容模型输出的 ```json ... ``` 代码围栏
    m = re.search(r"```(?:json)?\s*(.*?)```", raw, re.DOTALL | re.IGNORECASE)
    if m:
        raw = m.group(1).strip()
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        data = None
    if isinstance(data, dict):
        return data
    # 兜底：截取第一个 { 到最后一个 } 尝试解析
    start, end = raw.find("{"), raw.rfind("}")
    if 0 <= start < end:
        try:
            data = json.loads(raw[start : end + 1])
            return data if isinstance(data, dict) else None
        except Exception:  # noqa: BLE001
            return None
    return None


def _clean_text(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = re.sub(r"\s+", " ", value).strip()
    return text[:limit] or None


def _to_float(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def parse_ai_response(text: str) -> tuple[AiLocation | None, str | None]:
    """把模型输出解析为 AiLocation。返回 (location, error)。"""
    data = _extract_json(text)
    if data is None:
        return None, "AI 返回内容不是有效 JSON"
    if data.get("is_location") is False:
        return None, "AI 判断该内容不是位置/导航分享"

    name = _clean_text(data.get("name"), 80)
    addr = _clean_text(data.get("address") or data.get("addr"), 200)
    lat = _to_float(data.get("lat") if "lat" in data else data.get("latitude"))
    lng = _to_float(data.get("lng") if "lng" in data else data.get("longitude"))
    if lat is not None and lng is not None:
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
            lat = lng = None
    else:
        lat = lng = None
    sys_raw = str(data.get("coord_sys") or data.get("sys") or "wgs84").strip().lower()
    sys_name = _SYS_MAP.get(sys_raw, "wgs84")
    if sys_name not in SYS_VALUES:
        sys_name = "wgs84"
    mode_raw = str(data.get("mode") or "").strip().lower()
    mode = _MODE_MAP.get(mode_raw)
    if mode not in MODES:
        mode = None

    if name is None and addr is None and lat is None:
        return None, "AI 未提取到有效目的地"
    return (
        AiLocation(name=name, addr=addr, lat=lat, lng=lng, sys=sys_name, mode=mode),
        None,
    )


class AiLocationParser:
    """通过当前对话模型（LLM Provider）从非受支持分享/地址文本中提取目的地。"""

    def __init__(
        self,
        llm_call: LLMCall | None = None,
        *,
        timeout: float = AI_TIMEOUT_SECONDS,
    ) -> None:
        self._llm_call = llm_call
        self.timeout = max(0.05, float(timeout))

    @property
    def available(self) -> bool:
        return self._llm_call is not None

    async def parse(
        self, text: str, *, umo: str | None = None
    ) -> tuple[AiLocation | None, str | None]:
        """调用模型解析一条分享/地址文本；失败返回 (None, 可展示的错误提示)。"""
        if self._llm_call is None:
            return None, "AI 兜底不可用：未配置可用的对话模型（LLM Provider）"
        body = (text or "").strip()[:1500]
        if not body:
            return None, "内容为空"
        try:
            raw = await asyncio.wait_for(
                self._llm_call(SYSTEM_PROMPT, body, umo), timeout=self.timeout
            )
        except TimeoutError:
            return None, f"AI 兜底解析超时（超过 {int(self.timeout)} 秒）"
        except Exception as exc:  # noqa: BLE001 - 模型调用异常统一转成可读提示
            return None, f"AI 兜底解析失败：{redact_text(str(exc))[:120]}"
        return parse_ai_response(str(raw or ""))
