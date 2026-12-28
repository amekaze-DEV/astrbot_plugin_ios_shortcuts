"""默认导航 App 语义与 AI 兜底解析测试。

覆盖：
    - 受支持应用（高德/百度/腾讯）分享按来源 App 分配，不受 navigation.default_app 影响；
    - 非受支持来源（其它地图链接、地址文本）由 AI 兜底解析，并转写为默认导航 App 的路线规划链接；
    - JSON 解析、超时/异常/未配置模型等降级路径、未绑定不调用 AI、普通聊天不触发 AI。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from astrbot_plugin_ios_shortcuts.main import IosShortcutsPlugin
from astrbot_plugin_ios_shortcuts.rules import build_default_registry
from astrbot_plugin_ios_shortcuts.services import (
    AI_RULE_NAME,
    AiLocationParser,
    Binder,
    CircuitBreaker,
    ConfigManager,
    DeliveryService,
    Dispatcher,
    JsonStore,
    NavigationService,
    RateLimiter,
    parse_ai_response,
)
from astrbot_plugin_ios_shortcuts.services.binder import Contact

from tests.conftest import FakeChannel, FakeEvent, collect, make_config

IDENTITY = "testplat:user-1"

AMAP_TEXT = "高德地图 导航到灵隐寺 120.149,30.247"
BAIDU_TEXT = "百度地图 导航到天安门 116.3975,39.9087"
QQMAP_TEXT = "腾讯地图 导航到西湖 120.149,30.247"
APPLE_URL = "https://maps.apple.com/?q=%E8%A5%BF%E6%B9%96&ll=30.247,120.149"


class FakeLLM:
    """可脚本化的假 LLM 调用器：记录 system/user/umo 并返回预设文本或抛异常。"""

    def __init__(
        self, reply: str = "", *, exc: Exception | None = None, delay: float = 0.0
    ):
        self.reply = reply
        self.exc = exc
        self.delay = delay
        self.calls: list[tuple[str, str, str | None]] = []

    async def __call__(self, system_prompt: str, user_prompt: str, umo=None) -> str:
        self.calls.append((system_prompt, user_prompt, umo))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.reply


def ai_reply(**overrides) -> str:
    data = {
        "is_location": True,
        "name": "西湖",
        "address": "杭州市西湖区龙井路1号",
        "lat": 30.247,
        "lng": 120.149,
        "coord_sys": "wgs84",
        "mode": "car",
    }
    data.update(overrides)
    return json.dumps(data, ensure_ascii=False)


# ---------------- AI 输出解析 ----------------


def test_parse_ai_response_json_variants():
    loc, err = parse_ai_response("```json\n" + ai_reply(coord_sys="wgs84") + "\n```")
    assert err is None and loc is not None
    assert loc.name == "西湖" and loc.addr == "杭州市西湖区龙井路1号"
    assert loc.lat == pytest.approx(30.247) and loc.lng == pytest.approx(120.149)
    assert loc.sys == "wgs84" and loc.mode == "car"

    # 模型在 JSON 前后夹带解释文字 + 模型字段别名
    raw = '解析结果如下：{"is_location": true, "name": "天安门", "latitude": 39.9, "longitude": 116.4, "coord_sys": "bd09ll", "mode": "步行"} 完毕'
    loc2, err2 = parse_ai_response(raw)
    assert err2 is None and loc2 is not None
    assert loc2.name == "天安门" and loc2.sys == "bd09" and loc2.mode == "walk"
    assert loc2.lat == pytest.approx(39.9) and loc2.lng == pytest.approx(116.4)

    # 坐标越界：丢弃坐标但保留目的地名称
    loc3, err3 = parse_ai_response(ai_reply(lat=999, lng=999))
    assert (
        err3 is None and loc3 is not None and loc3.lat is None and loc3.name == "西湖"
    )

    # 非位置分享 / 非 JSON / 空结果
    loc4, err4 = parse_ai_response('{"is_location": false}')
    assert loc4 is None and "不是位置" in err4
    loc5, err5 = parse_ai_response("我不太确定")
    assert loc5 is None and "JSON" in err5
    loc6, err6 = parse_ai_response('{"is_location": true}')
    assert loc6 is None and "未提取到有效目的地" in err6

    # addr 别名与未知坐标系回退 wgs84
    loc7, _ = parse_ai_response(
        '{"is_location": true, "addr": "杭州市西湖区", "coord_sys": "mars"}'
    )
    assert loc7 is not None and loc7.addr == "杭州市西湖区" and loc7.sys == "wgs84"


@pytest.mark.asyncio
async def test_ai_location_parser_unavailable_timeout_and_error():
    # 未配置对话模型
    parser = AiLocationParser(None)
    assert parser.available is False
    loc, err = await parser.parse("地址：西湖")
    assert loc is None and "AI 兜底不可用" in err

    # 超时
    slow = AiLocationParser(FakeLLM(ai_reply(), delay=0.3), timeout=0.05)
    loc2, err2 = await slow.parse("地址：西湖")
    assert loc2 is None and "超时" in err2

    # 异常信息脱敏
    boom = AiLocationParser(FakeLLM(exc=RuntimeError("bad me@example.com")))
    loc3, err3 = await boom.parse("地址：西湖")
    assert loc3 is None and "AI 兜底解析失败" in err3
    assert "me@example.com" not in err3 and "m***@example.com" in err3

    # 正常返回
    ok = AiLocationParser(FakeLLM(ai_reply()))
    loc4, err4 = await ok.parse("地址：西湖", umo="umo:1")
    assert err4 is None and loc4 is not None and loc4.name == "西湖"


# ---------------- 触发粗筛 ----------------


def test_looks_like_location_input_heuristic():
    assert NavigationService.looks_like_location_input(APPLE_URL)
    assert NavigationService.looks_like_location_input(
        "https://maps.google.com/?q=西湖"
    )
    assert NavigationService.looks_like_location_input("surl.amap.com/abc123")
    assert NavigationService.looks_like_location_input("j.map.baidu.com/cc/CTw")
    assert NavigationService.looks_like_location_input(
        "uri.amap.com/marker?position=120.149,30.247"
    )
    assert NavigationService.looks_like_location_input("https://maps.app.goo.gl/abc123")
    assert NavigationService.looks_like_location_input("maps.app.goo.gl/abc123")
    assert NavigationService.looks_like_location_input("杭州市西湖区文三路90号")
    assert NavigationService.looks_like_location_input("地址：杭州市文三路")
    assert NavigationService.looks_like_location_input("地址：灵隐寺")
    assert NavigationService.looks_like_location_input("位置：西湖")
    assert NavigationService.looks_like_location_input("定位：天安门")
    assert NavigationService.looks_like_location_input("目的地：天安门")
    assert NavigationService.looks_like_location_input("坐标：30.247,120.149")
    assert NavigationService.looks_like_location_input("经纬度：30.247,120.149")
    assert NavigationService.looks_like_location_input("30.247,120.149")

    # 普通聊天（含常见地点词/普通网页链接/占位值）不得触发 AI 或回复未绑定
    for text in (
        "今天天气不错",
        "中午吃什么",
        "帮我写一段代码",
        "毫无关系的一段话",
        "我在市中心等你",
        "我想去学校",
        "帮我看看 https://example.com 这个链接",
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
        "百度一下你就知道",
        "高德地图和百度地图哪个好",
        "腾讯视频会员怎么退",
        "www.baidu.com",
        "notamap.com",
        "https://notamap.com/place/1",
        "maps.company.com",
        "https://maps.company.com/?q=西湖",
        "https://ditu.company.com/place/1",
        "",
    ):
        assert NavigationService.looks_like_location_input(text) is False


# ---------------- 默认导航 App：受支持来源按分享 App ----------------


@pytest.mark.asyncio
async def test_supported_shares_keep_source_app_and_skip_ai():
    cfg = ConfigManager(make_config(navigation__default_app="baidu"))
    llm = FakeLLM(ai_reply(name="不应被调用"))
    nav = NavigationService(
        build_default_registry(),
        None,
        cfg,
        ai_parser=AiLocationParser(llm),
    )
    cases = [
        (AMAP_TEXT, "amap", "iosamap://navi?"),
        (BAIDU_TEXT, "baidu", "baidumap://map/navi?"),
        (QQMAP_TEXT, "qqmap", "qqmap://map/routeplan?"),
    ]
    for text, expected_app, prefix in cases:
        intent, url, err = await nav.parse_only(text)
        assert err is None and intent is not None
        # 默认导航 App 设为百度也不影响受支持来源按分享 App 归属
        assert intent.app == expected_app
        assert url.startswith(prefix)
    assert llm.calls == []


# ---------------- AI 兜底 → 默认导航 App 路线规划链接 ----------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "default_app, prefix",
    [
        ("amap", "iosamap://path?"),
        ("baidu", "baidumap://map/direction?"),
        ("qqmap", "qqmap://map/routeplan?"),
    ],
)
async def test_ai_fallback_rewrites_unsupported_share_to_default_app_route(
    default_app, prefix
):
    cfg = ConfigManager(make_config(navigation__default_app=default_app))
    llm = FakeLLM(ai_reply())
    nav = NavigationService(
        build_default_registry(),
        None,
        cfg,
        ai_parser=AiLocationParser(llm),
    )
    intent, error, rule = await nav.parse_text(APPLE_URL, umo="umo:test")
    assert error is None and intent is not None and rule == AI_RULE_NAME
    assert intent.type == "route" and intent.app == default_app
    assert intent.name == "西湖" and intent.addr == "杭州市西湖区龙井路1号"
    assert intent.to is not None and intent.to.sys == "wgs84"
    assert intent.raw == APPLE_URL

    url = nav.build_url(intent)
    assert url.startswith(prefix)
    message = nav.build_message(intent, Contact(identity="u1", email="me@example.com"))
    assert message.url == url
    assert message.text == f"导航到 {url}"
    assert "路线规划" in message.subject
    # 面向默认 App 的提示词与 umo 透传
    assert len(llm.calls) == 1
    assert llm.calls[0][1] == APPLE_URL and llm.calls[0][2] == "umo:test"


@pytest.mark.asyncio
async def test_ai_fallback_name_only_uses_default_app_route_link():
    cfg = ConfigManager(make_config(navigation__default_app="amap"))
    llm = FakeLLM(
        json.dumps({"is_location": True, "name": "灵隐寺", "lat": None, "lng": None})
    )
    nav = NavigationService(
        build_default_registry(), None, cfg, ai_parser=AiLocationParser(llm)
    )
    intent, url, err = await nav.parse_only("地址：杭州灵隐寺")
    assert err is None and intent is not None
    assert intent.type == "route" and intent.app == "amap" and intent.to is None
    assert (
        url.startswith("iosamap://path?") and "dname=%E7%81%B5%E9%9A%90%E5%AF%BA" in url
    )


@pytest.mark.asyncio
async def test_ai_fallback_not_location_and_disabled_switch():
    cfg = ConfigManager(make_config())
    llm = FakeLLM(json.dumps({"is_location": False}))
    nav = NavigationService(
        build_default_registry(), None, cfg, ai_parser=AiLocationParser(llm)
    )
    intent, error, rule = await nav.parse_text(APPLE_URL)
    assert intent is None and "不是位置" in error and rule is None

    # 关闭 AI 兜底开关：不调用模型，也不匹配
    off = ConfigManager(make_config(navigation__ai_fallback=False))
    llm2 = FakeLLM(ai_reply())
    nav2 = NavigationService(
        build_default_registry(), None, off, ai_parser=AiLocationParser(llm2)
    )
    intent2, error2, rule2 = await nav2.parse_text(APPLE_URL)
    assert intent2 is None and error2 is None and rule2 is None
    assert llm2.calls == []


# ---------------- Dispatcher 编排：AI 兜底完整链路 ----------------


def _make_dispatcher(tmp_path, cfg, llm: FakeLLM | None, ch: FakeChannel):
    registry = build_default_registry()
    binder = Binder(JsonStore(tmp_path / "bindings.json"))
    delivery = DeliveryService(
        {"email:agently": ch},
        ["email:agently"],
        limiter=RateLimiter(cooldown_seconds=0),
        breaker=CircuitBreaker(),
        retry_count=0,
    )
    dispatcher = Dispatcher(
        registry,
        None,
        binder,
        delivery,
        cfg,
        ai_parser=AiLocationParser(llm) if llm is not None else None,
    )
    return binder, dispatcher


@pytest.mark.asyncio
async def test_dispatcher_ai_fallback_end_to_end(tmp_path):
    cfg = ConfigManager(make_config(navigation__default_app="baidu"))
    llm = FakeLLM(ai_reply())
    ch = FakeChannel()
    binder, dispatcher = _make_dispatcher(tmp_path, cfg, llm, ch)
    await binder.load()
    await binder.bind_verified(IDENTITY, "email", "me@example.com")

    out = await dispatcher.handle_text(APPLE_URL, IDENTITY)
    assert out.matched and out.rule == AI_RULE_NAME and out.delivery is not None
    assert out.delivery.ok is True
    assert len(ch.calls) == 1
    to, message = ch.calls[0]
    assert to == "me@example.com"
    assert message.url.startswith("baidumap://map/direction?")
    assert "百度地图·路线规划" in out.user_message
    assert "已发送到 m***@example.com" in out.user_message
    assert llm.calls and llm.calls[0][1] == APPLE_URL


@pytest.mark.asyncio
async def test_dispatcher_plain_chat_ignored_and_unbound_parses_before_bind(tmp_path):
    cfg = ConfigManager(make_config())
    llm = FakeLLM(ai_reply())
    ch = FakeChannel()
    binder, dispatcher = _make_dispatcher(tmp_path, cfg, llm, ch)
    await binder.load()

    # 普通聊天不触发 AI
    plain = await dispatcher.handle_text("今天天气不错", IDENTITY)
    assert plain.matched is False and llm.calls == [] and ch.calls == []

    # 未绑定用户发非受支持分享：先解析确认是有效分享，再提示绑定
    unbound = await dispatcher.handle_text(APPLE_URL, IDENTITY)
    assert unbound.matched is True and unbound.needs_bind is True
    assert len(llm.calls) == 1 and ch.calls == []
    assert "/sc bind" in unbound.user_message

    # 群聊默认关闭：不触发 AI
    await binder.bind_verified(IDENTITY, "email", "me@example.com")
    group = await dispatcher.handle_text(APPLE_URL, IDENTITY, is_private=False)
    assert group.matched is False and len(llm.calls) == 1 and ch.calls == []


# ---------------- 插件入口：接入 AstrBot LLM Provider ----------------


class _FakeProvider:
    def __init__(self, reply: str = ai_reply()):
        self.reply = reply
        self.calls: list[dict] = []

    async def text_chat(self, prompt=None, system_prompt=None, **kwargs):
        self.calls.append(
            {"prompt": prompt, "system_prompt": system_prompt, "kwargs": kwargs}
        )
        return SimpleNamespace(completion_text=self.reply)


class _FakeContext:
    def __init__(self, provider=None):
        self.provider = provider
        self.umos: list[str | None] = []

    async def get_using_provider_async(self, umo=None):
        self.umos.append(umo)
        return self.provider


def _swap_channel(plugin):
    fake = FakeChannel()
    for key in list(plugin.channels):
        plugin.channels[key] = fake
    plugin.delivery._channels = plugin.channels
    plugin.delivery._order = list(plugin.channels)
    return fake


@pytest.mark.asyncio
async def test_plugin_ai_fallback_address_share_converts_and_replies(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("IOS_SHORTCUTS_DATA_DIR", str(tmp_path / "data"))
    provider = _FakeProvider(
        ai_reply(name="灵隐寺", address="杭州市西湖区灵隐路法云弄1号")
    )
    plugin = IosShortcutsPlugin(_FakeContext(provider), make_config())
    await plugin.initialize()
    try:
        await plugin.binder.bind_verified(IDENTITY, "email", "me@example.com")
        fake = _swap_channel(plugin)
        ev = FakeEvent("地址：灵隐寺")
        out = await collect(plugin.on_any_message(ev))
        assert out and "已发送到 m***@example.com" in out[0]
        assert ev.stopped is True
        assert len(provider.calls) == 1
        assert provider.calls[0]["prompt"] == "地址：灵隐寺"
        to, message = fake.calls[0]
        assert to == "me@example.com"
        assert message.url.startswith("iosamap://path?")
        assert "灵隐寺" in message.subject
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_plugin_ai_fallback_uses_astrbot_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("IOS_SHORTCUTS_DATA_DIR", str(tmp_path / "data"))
    provider = _FakeProvider(ai_reply())
    ctx = _FakeContext(provider)
    plugin = IosShortcutsPlugin(ctx, make_config(navigation__default_app="baidu"))
    await plugin.initialize()
    try:
        await plugin.binder.bind_verified(IDENTITY, "email", "me@example.com")
        fake = _swap_channel(plugin)
        ev = FakeEvent(APPLE_URL)
        out = await collect(plugin.on_any_message(ev))
        assert out and "已发送到 m***@example.com" in out[0]
        assert ev.stopped is True
        assert len(provider.calls) == 1
        assert provider.calls[0]["prompt"] == APPLE_URL
        assert "JSON" in provider.calls[0]["system_prompt"]
        # 传入会话 umo 以便会话隔离模型选择
        assert ctx.umos == ["testplat:private:user-1"]
        to, message = fake.calls[0]
        assert to == "me@example.com"
        assert message.url.startswith("baidumap://map/direction?")
        assert "路线规划" in message.subject

        # /sc parse 同样支持 AI 兜底并显示「命中规则：AI 兜底」
        preview = "\n".join(await collect(plugin.sc_parse(FakeEvent(""), APPLE_URL)))
        assert "命中规则：AI 兜底" in preview
        assert "类型：route（路线规划）" in preview
        assert "baidumap://map/direction?" in preview
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_plugin_ai_fallback_without_provider_is_silent_and_parse_reports_error(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("IOS_SHORTCUTS_DATA_DIR", str(tmp_path / "data"))
    plugin = IosShortcutsPlugin(_FakeContext(None), make_config())
    await plugin.initialize()
    try:
        await plugin.binder.bind_verified(IDENTITY, "email", "me@example.com")
        fake = _swap_channel(plugin)
        ev = FakeEvent(APPLE_URL)
        out = await collect(plugin.on_any_message(ev))
        assert out == [] and ev.stopped is False
        assert fake.calls == []
        # /sc parse 仍返回可读错误
        preview = "\n".join(await collect(plugin.sc_parse(FakeEvent(""), APPLE_URL)))
        assert "未匹配或解析失败" in preview
        assert "AI 兜底解析失败" in preview
        assert "未配置可用的对话模型" in preview
    finally:
        await plugin.terminate()
