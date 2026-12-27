"""架构拆分测试：导航解析（NavigationService）与邮件发送（MailService）解耦。"""

from __future__ import annotations

import pytest
from astrbot_plugin_ios_shortcuts.channels.base import render_email_body
from astrbot_plugin_ios_shortcuts.rules import build_default_registry
from astrbot_plugin_ios_shortcuts.services import (
    Binder,
    CircuitBreaker,
    ConfigManager,
    DedupCache,
    DeliveryService,
    Dispatcher,
    JsonStore,
    MailService,
    NavigationService,
    RateLimiter,
)
from astrbot_plugin_ios_shortcuts.services.binder import Contact

from tests.conftest import FakeChannel, make_config


@pytest.mark.asyncio
async def test_navigation_service_parses_and_composes_without_mail():
    cfg = ConfigManager(make_config(navigation__name="回家导航"))
    registry = build_default_registry()
    nav = NavigationService(registry, None, cfg)
    # 导航模块不持有投递/绑定依赖
    assert not hasattr(nav, "delivery") and not hasattr(nav, "binder")

    intent, url, err = await nav.parse_only("高德地图 导航到灵隐寺 120.149,30.247")
    assert err is None and intent is not None and intent.name == "灵隐寺"
    assert url.startswith("iosamap://navi?")
    # 默认策略来自 navigation 模块配置
    msg = nav.build_message(intent, Contact(identity="u1", email="me@example.com"))
    assert "[回家导航]" in msg.subject
    assert msg.url == url
    assert render_email_body(msg) == f"导航到 {url}\n"

    # 通道测试示例邮件也由导航模块产出
    test_msg = nav.build_test_message(Contact(identity="u1", email="me@example.com"))
    assert "通道测试" in test_msg.subject and test_msg.dedup_key is None
    assert test_msg.url.startswith("iosamap://navi?")


@pytest.mark.asyncio
async def test_mail_service_sends_generic_email_without_navigation(tmp_path):
    cfg = ConfigManager(make_config())
    store = JsonStore(tmp_path / "bindings.json")
    binder = Binder(store)
    await binder.load()
    await binder.bind_verified("u1", "email", "me@example.com")
    ch = FakeChannel()
    delivery = DeliveryService(
        {"email:agently": ch},
        ["email:agently"],
        limiter=RateLimiter(cooldown_seconds=0),
        breaker=CircuitBreaker(),
        dedup=DedupCache(),
        retry_count=0,
    )
    mail = MailService(binder, delivery, cfg)
    # 邮件服务不持有导航规则/解析器依赖
    assert not hasattr(mail, "registry") and not hasattr(mail, "resolver")

    # 通用非导航邮件（未来其它解析结果）：按绑定邮箱发送
    res = await mail.send_email(
        "u1",
        "其他解析结果",
        "这是一封非导航邮件",
        bypass_dedup=True,
    )
    assert res.ok is True and res.channel == "email:agently"
    to, message = ch.calls[0]
    assert to == "me@example.com"
    assert message.subject == "其他解析结果"
    assert message.text == "这是一封非导航邮件"
    assert message.url is None

    # 显式指定 target 时覆盖绑定邮箱
    res2 = await mail.send_email(
        "u1", "通知", "正文", target="other@example.com", bypass_dedup=True
    )
    assert res2.ok is True and ch.calls[1][0] == "other@example.com"

    # 验证码邮件由邮件服务独立承载，主题为 CarPlay助手
    res3 = await mail.send_verification_code("u2", "new@example.com", "123456")
    assert res3.ok is True
    assert "123456" in ch.calls[2][1].text
    assert "CarPlay助手" in ch.calls[2][1].subject
    assert ch.calls[2][1].url is None


@pytest.mark.asyncio
async def test_dispatcher_orchestrates_navigation_and_mail_modules(tmp_path):
    cfg = ConfigManager(make_config())
    registry = build_default_registry()
    binder = Binder(JsonStore(tmp_path / "bindings.json"))
    await binder.load()
    ch = FakeChannel()
    delivery = DeliveryService(
        {"email:agently": ch},
        ["email:agently"],
        limiter=RateLimiter(cooldown_seconds=0),
        breaker=CircuitBreaker(),
        dedup=DedupCache(),
        retry_count=0,
    )
    dispatcher = Dispatcher(registry, None, binder, delivery, cfg)
    assert isinstance(dispatcher.navigation, NavigationService)
    assert isinstance(dispatcher.mail, MailService)
    # 委托接口保持可用
    intent, _err, rule = await dispatcher.parse_text(
        "高德地图 导航到灵隐寺 120.149,30.247"
    )
    assert rule == "amap" and intent is not None
    assert dispatcher.build_url(intent).startswith("iosamap://navi?")
    await binder.bind_verified("u1", "email", "me@example.com")
    out = await dispatcher.handle_text("高德地图 导航到灵隐寺 120.149,30.247", "u1")
    assert out.matched and out.delivery is not None and out.delivery.ok is True
    assert ch.calls[0][0] == "me@example.com"
