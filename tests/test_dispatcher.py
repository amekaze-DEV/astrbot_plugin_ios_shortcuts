"""消息调度测试（P4/P8）：解析 → 绑定 → URL → 投递 → 回执 全链路。"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest
from astrbot_plugin_ios_shortcuts.rules import (
    ResolvedLink,
    ShortLinkError,
    build_default_registry,
)
from astrbot_plugin_ios_shortcuts.services.binder import Binder
from astrbot_plugin_ios_shortcuts.services.config_manager import ConfigManager
from astrbot_plugin_ios_shortcuts.services.delivery import (
    CircuitBreaker,
    DeliveryService,
    RateLimiter,
)
from astrbot_plugin_ios_shortcuts.services.dispatcher import Dispatcher
from astrbot_plugin_ios_shortcuts.services.store import JsonStore

from tests.conftest import FakeChannel, make_config

IDENTITY = "testplat:user-1"
OLD_DEDUP_PROMPT = "这条分享刚刚已经发送过，已跳过重复发送（去重窗口内不会重复扣费）。"


class FakeResolver:
    def __init__(self, mapping=None):
        self.mapping = mapping or {}
        self.calls: list[str] = []

    async def resolve(self, url: str) -> ResolvedLink:
        self.calls.append(url)
        item = self.mapping.get(url)
        if item is None:
            raise ShortLinkError("未配置的测试短链")
        if isinstance(item, Exception):
            raise item
        if isinstance(item, ResolvedLink):
            return item
        return ResolvedLink(url=item)


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Rig:
    def __init__(self, tmp_path, config=None, resolver=None, script=None):
        self.cfg_dict = config or make_config()
        self.cfg = ConfigManager(self.cfg_dict)
        self.store = JsonStore(tmp_path / "bindings.json")
        self.binder = Binder(self.store)
        self.registry = build_default_registry()
        self.channel = FakeChannel(script=script)
        self.clock = FakeClock()
        self.resolver = resolver or FakeResolver()
        self.delivery = DeliveryService(
            {"email": self.channel},
            ["email"],
            limiter=RateLimiter(
                daily_limit=200,
                user_daily_limit=30,
                cooldown_seconds=self.cfg.get_int(
                    "security.cooldown_seconds", 10
                ),
                clock=self.clock,
            ),
            breaker=CircuitBreaker(clock=self.clock),
            retry_count=0,
            clock=self.clock,
        )
        self.dispatcher = Dispatcher(
            self.registry, self.resolver, self.binder, self.delivery, self.cfg
        )

    async def bind(self, email="me@example.com"):
        await self.binder.load()
        await self.binder.bind_verified(IDENTITY, "email", email)


@pytest.mark.asyncio
async def test_handle_text_unmatched_is_silent(tmp_path):
    rig = Rig(tmp_path)
    await rig.bind()
    out = await rig.dispatcher.handle_text("今天天气不错", IDENTITY)
    assert out.matched is False
    assert out.user_message == ""
    assert rig.channel.calls == []


@pytest.mark.asyncio
async def test_handle_text_unbound_user_gets_bind_hint(tmp_path):
    rig = Rig(tmp_path)
    await rig.binder.load()
    out = await rig.dispatcher.handle_text(
        "高德地图 导航到灵隐寺 120.149,30.247", IDENTITY
    )
    assert out.matched is True and out.needs_bind is True
    assert out.rule == "amap"
    assert "/sc bind" in out.user_message
    assert out.delivery is None
    assert rig.channel.calls == []


@pytest.mark.asyncio
async def test_handle_text_unbound_invalid_share_is_silent(tmp_path):
    """未绑定用户发送解析失败的分享：先解析失败，静默放行不提示绑定。"""
    rig = Rig(tmp_path, resolver=FakeResolver())
    await rig.binder.load()
    out = await rig.dispatcher.handle_text("https://surl.amap.com/unknown", IDENTITY)
    assert out.matched is False
    assert out.needs_bind is False and out.user_message == ""
    assert rig.channel.calls == []

    # 普通消息同样不提示绑定
    plain = await rig.dispatcher.handle_text("这个区域的路很堵", IDENTITY)
    assert plain.matched is False and plain.user_message == ""


@pytest.mark.asyncio
async def test_handle_text_success_generates_url_and_sends(tmp_path):
    rig = Rig(tmp_path)
    await rig.bind()
    out = await rig.dispatcher.handle_text(
        "高德地图 导航到灵隐寺 120.149,30.247", IDENTITY
    )
    assert out.matched is True and out.delivery is not None and out.delivery.ok is True
    assert out.rule == "amap"
    assert out.intent.type == "nav" and out.intent.name == "灵隐寺"
    assert out.intent.to.sys == "gcj02"

    # 主链接为高德地图 iOS 功能 URL（Deep Link），可直接在 iPhone 打开高德导航
    url = out.deep_link
    assert url.startswith("iosamap://navi?")
    q = parse_qs(urlsplit(url).query, keep_blank_values=True)
    assert q["sourceApplication"] == ["astrbot"]
    assert q["poiname"] == ["灵隐寺"]
    assert q["lat"] == ["30.247"] and q["lon"] == ["120.149"]
    assert q["dev"] == ["0"] and q["style"] == ["2"]

    # 投递调用与回执脱敏
    to, message = rig.channel.calls[0]
    assert to == "me@example.com"
    assert message.url == url
    assert message.url_label == "导航到"
    assert message.text == f"导航到 {url}"
    assert "高德地图" in message.subject and "灵隐寺" in message.subject
    from astrbot_plugin_ios_shortcuts.channels.base import render_email_body

    # 邮件正文只有同一行「导航到 URL」，无其他多余字符
    assert render_email_body(message) == f"导航到 {url}\n"
    assert "已发送到 m***@example.com" in out.user_message
    assert "me@example.com" not in out.user_message


@pytest.mark.asyncio
async def test_baidu_and_qqmap_email_body_keep_same_nav_style(tmp_path):
    cases = [
        ("百度地图 导航到天安门 116.3975,39.9087", "baidumap://map/navi?"),
        ("腾讯地图 导航到西湖 120.149,30.247", "qqmap://map/routeplan?"),
    ]
    for i, (text, prefix) in enumerate(cases):
        rig = Rig(tmp_path / f"case{i}")
        await rig.bind()
        out = await rig.dispatcher.handle_text(text, IDENTITY)
        assert out.delivery is not None and out.delivery.ok
        msg = rig.channel.calls[0][1]
        assert msg.url.startswith(prefix)
        # 正文范式与高德一致：同一行「导航到 URL」，无其他字符
        assert msg.text == f"导航到 {msg.url}"
        assert msg.url_label == "导航到"


@pytest.mark.asyncio
async def test_handle_text_short_link_resolution(tmp_path):
    final = "https://wb.amap.com/?p=B0FF,30.247,120.149,%E8%A5%BF%E6%B9%96,%E6%9D%AD%E5%B7%9E,310000"
    resolver = FakeResolver({"https://surl.amap.com/abc": final})
    rig = Rig(tmp_path, resolver=resolver)
    await rig.bind()
    out = await rig.dispatcher.handle_text(
        "看看这个位置 https://surl.amap.com/abc", IDENTITY
    )
    assert out.matched and out.delivery.ok
    assert resolver.calls == ["https://surl.amap.com/abc"]
    assert out.intent.type == "loc" and out.intent.name == "西湖"


@pytest.mark.asyncio
async def test_handle_text_short_link_failure_is_silent(tmp_path):
    rig = Rig(tmp_path, resolver=FakeResolver())
    await rig.bind()
    out = await rig.dispatcher.handle_text("https://surl.amap.com/unknown", IDENTITY)
    assert out.matched is False
    assert out.delivery is None
    assert out.error and "短链解析失败" in out.error
    assert out.user_message == ""
    assert rig.channel.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "百度一下你就知道",
        "高德地图和百度地图哪个好",
        "腾讯视频会员怎么退",
        "www.baidu.com",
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
    ],
)
async def test_handle_text_non_share_messages_are_silent(tmp_path, text):
    rig = Rig(tmp_path)
    await rig.bind()
    out = await rig.dispatcher.handle_text(text, IDENTITY)
    assert out.matched is False
    assert out.user_message == ""
    assert rig.channel.calls == []


@pytest.mark.asyncio
async def test_auto_trigger_disabled_blocks_send(tmp_path):
    rig = Rig(tmp_path, config=make_config(navigation__auto_trigger=False))
    await rig.bind()
    out = await rig.dispatcher.handle_text(
        "高德地图 导航到灵隐寺 120.149,30.247", IDENTITY
    )
    assert out.matched is True and out.delivery is None
    assert "自动触发已关闭" in out.user_message
    assert rig.channel.calls == []


@pytest.mark.asyncio
async def test_group_chat_restrictions(tmp_path):
    rig = Rig(tmp_path, config=make_config(navigation__group_enabled=False))
    await rig.bind()
    # 群聊关闭：静默
    assert (
        await rig.dispatcher.handle_text(
            "高德地图 导航到灵隐寺 120.149,30.247", IDENTITY, is_private=False
        )
    ).matched is False
    assert rig.channel.calls == []

    rig2 = Rig(
        tmp_path / "g",
        config=make_config(
            navigation__group_enabled=True, navigation__group_require_at=True
        ),
    )
    await rig2.bind()
    # 群聊开启但未 @机器人：静默
    assert (
        await rig2.dispatcher.handle_text(
            "高德地图 导航到灵隐寺 120.149,30.247",
            IDENTITY,
            is_private=False,
            mentioned=False,
        )
    ).matched is False
    # @机器人后触发
    out = await rig2.dispatcher.handle_text(
        "高德地图 导航到灵隐寺 120.149,30.247",
        IDENTITY,
        is_private=False,
        mentioned=True,
    )
    assert out.matched and out.delivery.ok and len(rig2.channel.calls) == 1


@pytest.mark.asyncio
async def test_parse_only_roundtrip_and_errors(tmp_path):
    rig = Rig(tmp_path)
    intent, url, error = await rig.dispatcher.parse_only(
        "https://uri.amap.com/marker?position=120.149,30.247&name=%E8%A5%BF%E6%B9%96"
    )
    assert error is None and intent.type == "loc"
    assert url.startswith("iosamap://path?")
    q = parse_qs(urlsplit(url).query, keep_blank_values=True)
    assert q["dname"] == ["西湖"]
    assert q["dlat"] == ["30.247"] and q["dlon"] == ["120.149"]
    assert q["slat"] == [""] and q["slon"] == [""]
    assert rig.channel.calls == []  # parse_only 绝不发送

    intent2, url2, error2 = await rig.dispatcher.parse_only("毫无关系的一段话")
    assert intent2 is None and url2 is None and error2

    intent3, _url3, error3 = await rig.dispatcher.parse_only(
        "https://surl.amap.com/unknown"
    )
    assert intent3 is None and "短链解析失败" in error3


@pytest.mark.asyncio
async def test_repeated_share_is_sent_again(tmp_path):
    rig = Rig(tmp_path)
    await rig.bind()
    first = await rig.dispatcher.handle_text(
        "高德地图 导航到灵隐寺 120.149,30.247", IDENTITY
    )
    assert first.delivery.ok is True
    # 越过默认 10 秒冷却后再次分享同一位置：不再被去重拦截
    rig.clock.advance(11)
    second = await rig.dispatcher.handle_text(
        "高德地图 导航到灵隐寺 120.149,30.247", IDENTITY
    )
    assert second.delivery is not None and second.delivery.ok is True
    assert "已发送到" in second.user_message
    assert OLD_DEDUP_PROMPT not in second.user_message
    assert len(rig.channel.calls) == 2
    # 两次独立分享各自生成唯一幂等键
    keys = [msg.dedup_key for _, msg in rig.channel.calls]
    assert all(keys) and keys[0] != keys[1]


@pytest.mark.asyncio
async def test_default_cooldown_second_share_is_rate_limited(tmp_path):
    rig = Rig(tmp_path)  # 默认配置：security.cooldown_seconds = 10
    await rig.bind()
    text = "高德地图 导航到灵隐寺 120.149,30.247"
    first = await rig.dispatcher.handle_text(text, IDENTITY)
    assert first.delivery is not None and first.delivery.ok is True
    second = await rig.dispatcher.handle_text(text, IDENTITY)
    assert second.delivery is not None
    assert second.delivery.ok is False
    assert second.delivery.error_kind == "rate_limit"
    assert "操作过于频繁" in second.user_message
    assert "去重" not in second.user_message
    assert OLD_DEDUP_PROMPT not in second.user_message
    assert len(rig.channel.calls) == 1
    # 冷却结束后可再次发送，且仍是独立的新幂等键
    rig.clock.advance(11)
    third = await rig.dispatcher.handle_text(text, IDENTITY)
    assert third.delivery is not None and third.delivery.ok is True
    keys = [msg.dedup_key for _, msg in rig.channel.calls]
    assert len(keys) == 2 and keys[0] != keys[1]


@pytest.mark.asyncio
async def test_binding_name_override_in_subject_and_deep_link(tmp_path):
    rig = Rig(tmp_path)
    await rig.bind()
    await rig.binder.set_shortcut_name(IDENTITY, "回家导航")
    out = await rig.dispatcher.handle_text(
        "高德地图 导航到灵隐寺 120.149,30.247", IDENTITY
    )
    assert out.delivery.ok
    assert out.deep_link.startswith("iosamap://navi?")
    message = rig.channel.calls[0][1]
    assert "回家导航" in message.subject
    assert message.url_label == "导航到"
    assert "回家导航" not in message.url  # 深链本身与标签名无关


@pytest.mark.asyncio
async def test_send_verification_code_goes_to_target_address(tmp_path):
    rig = Rig(tmp_path)
    await rig.binder.load()
    res = await rig.dispatcher.send_verification_code(
        IDENTITY, "new@example.com", "654321"
    )
    assert res.ok is True
    assert len(rig.channel.calls) == 1
    to, message = rig.channel.calls[0]
    assert to == "new@example.com"
    assert "验证码" in message.subject
    assert "654321" in message.text
    assert message.url is None
    assert message.dedup_key is None


@pytest.mark.asyncio
async def test_send_test_message_uses_bound_address_and_sample_url(tmp_path):
    rig = Rig(tmp_path)
    await rig.bind()
    res = await rig.dispatcher.send_test_message(IDENTITY)
    assert res.ok is True
    to, message = rig.channel.calls[0]
    assert to == "me@example.com"
    assert "通道测试" in message.subject
    assert message.url and message.url.startswith("iosamap://navi?")
    q = parse_qs(urlsplit(message.url).query)
    assert q["poiname"] == ["西湖风景名胜区"]
    assert q["lat"] == ["30.247"] and q["lon"] == ["120.149"]
    assert message.url_label == "导航到"
    assert message.text == f"导航到 {message.url}"

    # 未绑定且未指定 target → 无可用通道
    rig2 = Rig(tmp_path / "2")
    await rig2.binder.load()
    res2 = await rig2.dispatcher.send_test_message("testplat:nobody")
    assert res2.ok is False and res2.error_kind == "config"


@pytest.mark.asyncio
async def test_default_app_config_applies_to_auto_intent(tmp_path):
    rig = Rig(tmp_path, config=make_config(navigation__default_app="baidu"))
    await rig.bind()
    # 声明式规则产出 app=auto，应按 default_app 填充为 baidu
    rig.cfg.set(
        "navigation.declarative_rules",
        '[{"name": "demo", "pattern": "demo://p\\\\?lat=(?P<to_lat>-?\\\\d+\\\\.\\\\d+)&lng=(?P<to_lng>-?\\\\d+\\\\.\\\\d+)", "app": "auto", "type": "loc", "sys": "gcj02"}]',
    )
    rig.registry.set_declarative_rules(rig.cfg.declarative_valid_specs())
    out = await rig.dispatcher.handle_text("demo://p?lat=30.247&lng=120.149", IDENTITY)
    assert out.matched and out.intent is not None
    assert out.intent.app == "baidu"
    assert out.delivery.ok
