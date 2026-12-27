"""可靠性加固测试（P5）：错误分类可执行提示、成本保护、熔断告警与自检可见性、优雅降级。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from astrbot_plugin_ios_shortcuts.channels.base import (
    Channel,
    Message,
    SendResult,
    classify_message,
)
from astrbot_plugin_ios_shortcuts.main import IosShortcutsPlugin

from tests.conftest import FakeChannel, FakeEvent, collect, make_config

ADMIN = FakeEvent("", sender_id="admin-1")
IDENTITY = "testplat:user-1"


class SlowChannel(Channel):
    name = "slow"
    provider = "slow_provider"
    kind = "email"
    supports_url = True

    def __init__(self, error: str | None = None):
        self.error = error
        self.calls = 0

    async def send(self, to: str, content: Message) -> SendResult:
        self.calls += 1
        if self.error:
            return SendResult(
                ok=False, error=self.error, error_kind="network", retryable=True
            )
        return SendResult(ok=True, provider_msg_id="OK")


@pytest.fixture
def make_plugin(tmp_path, monkeypatch):
    counter = {"n": 0}

    def _make(config=None):
        counter["n"] += 1
        monkeypatch.setenv(
            "IOS_SHORTCUTS_DATA_DIR", str(tmp_path / f"data{counter['n']}")
        )
        return IosShortcutsPlugin(
            SimpleNamespace(), config if config is not None else make_config()
        )

    return _make


# ---------------- 错误分类给出可执行提示 ----------------


@pytest.mark.parametrize(
    "code, msg, expect_words",
    [
        ("InvalidAccessKeyId.NotFound", "bad key", ["AK/SK", "授权码"]),
        ("isv.AMOUNT_NOT_ENOUGH", "余额不足", ["充值", "额度"]),
        ("isv.BUSINESS_LIMIT_CONTROL", "流控", ["限频", "重试"]),
        ("isv.SMS_TEMPLATE_ILLEGAL", "模板未审核", ["模板", "审核"]),
        ("InternalError", "connection timed out", ["网络", "重试"]),
        ("UnknownError", "???", ["/sc doctor"]),
    ],
)
def test_error_classification_gives_actionable_hints(code, msg, expect_words):
    kind, retryable, hint = classify_message(code, msg)
    for w in expect_words:
        assert w in hint, f"提示缺少关键词 {w}: {hint}"
    assert isinstance(kind, str) and isinstance(retryable, bool)


# ---------------- 成本保护：未绑定不可触发 + 每日上限 + 单用户冷却 ----------------


@pytest.mark.asyncio
async def test_unbound_user_cannot_trigger_send(make_plugin):
    p = make_plugin()
    await p.initialize()
    try:
        fake = FakeChannel()
        p.channels["email:aliyun"] = fake
        p.delivery._channels = p.channels
        ev = FakeEvent("高德地图 导航到灵隐寺 120.149,30.247")
        out = "\n".join(await collect(p.on_any_message(ev)))
        assert "还未绑定" in out
        assert "/sc bind" in out
        assert fake.calls == []
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_daily_global_limit_blocks_second_send(make_plugin):
    p = make_plugin(make_config(security__daily_limit=1, security__cooldown_seconds=0))
    await p.initialize()
    try:
        await p.binder.bind_verified(IDENTITY, "email", "me@example.com")
        fake = FakeChannel()
        p.channels["email:aliyun"] = fake
        p.delivery._channels = p.channels
        out1 = "\n".join(
            await collect(
                p.on_any_message(FakeEvent("高德地图 导航到灵隐寺 120.149,30.247"))
            )
        )
        assert "已发送到" in out1
        out2 = "\n".join(
            await collect(
                p.on_any_message(FakeEvent("高德地图 导航到西湖 120.149,30.247"))
            )
        )
        assert "全局限日" in out2
        assert len(fake.calls) == 1
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_circuit_breaker_alerts_admin_and_shows_in_doctor(make_plugin):
    cfg = make_config(
        advanced__circuit_fail_threshold=2,
        advanced__circuit_cooldown_seconds=60,
        advanced__retry_count=0,
        security__user_daily_limit=10,
        security__per_minute_limit=0,
        security__cooldown_seconds=0,
    )
    p = make_plugin(cfg)
    await p.initialize()
    try:
        await p.binder.bind_verified(IDENTITY, "email", "me@example.com")
        slow = SlowChannel(error="upstream 503 unavailable")
        p.channels["email:aliyun"] = slow
        p.delivery._channels = p.channels
        # 两次不同内容触发两次失败 → 熔断打开并告警
        await collect(
            p.on_any_message(FakeEvent("高德地图 导航到灵隐寺 120.149,30.247"))
        )
        await collect(p.on_any_message(FakeEvent("高德地图 导航到西湖 120.149,30.251")))
        assert slow.calls == 2
        assert p.delivery.breaker.state("email:aliyun") == "open"
        assert any("熔断" in msg for _, msg in p._alerts)

        # 熔断后第三次直接跳过通道
        out3 = "\n".join(
            await collect(
                p.on_any_message(FakeEvent("高德地图 导航到雷峰塔 120.148,30.231"))
            )
        )
        assert "熔断" in out3
        assert slow.calls == 2

        doctor = "\n".join(await collect(p.sc_doctor(ADMIN)))
        assert "熔断中" in doctor
        assert "最近告警" in doctor
        assert "失败:2" in doctor
    finally:
        await p.terminate()


# ---------------- 优雅降级：无通道时 /sc parse 仍可用 ----------------


@pytest.mark.asyncio
async def test_no_channel_parse_still_works_and_send_reports_clearly(make_plugin):
    p = make_plugin(make_config(channels__mail_providers=[]))
    await p.initialize()
    try:
        assert p.disabled is False
        assert p.channels == {}
        await p.binder.bind_verified(IDENTITY, "email", "me@example.com")

        preview = "\n".join(
            await collect(
                p.sc_parse(FakeEvent(""), "高德地图 导航到灵隐寺 120.149,30.247")
            )
        )
        assert "iosamap://navi?" in preview

        out = "\n".join(
            await collect(
                p.on_any_message(FakeEvent("高德地图 导航到灵隐寺 120.149,30.247"))
            )
        )
        assert "发送失败" in out and "没有可用通道" in out

        test_out = "\n".join(
            await collect(p.sc_test(FakeEvent("", sender_id="user-1")))
        )
        assert "没有可用邮件通道" in test_out or "未绑定" in test_out
    finally:
        await p.terminate()


# ---------------- 结构化日志含 trace_id 且不泄露敏感信息 ----------------


@pytest.mark.asyncio
async def test_trace_logs_and_no_secret_leak(make_plugin, caplog):
    p = make_plugin(make_config(channels__mail_providers=[]))
    await p.initialize()
    try:
        await p.binder.bind_verified(IDENTITY, "email", "secret-user@example.com")
        out = await p.dispatcher.handle_text(
            "高德地图 导航到灵隐寺 120.149,30.247", IDENTITY, is_private=True
        )
        assert out.trace_id and len(out.trace_id) == 8
        assert out.delivery is not None and out.delivery.ok is False
        # 回执与日志都不应泄露完整邮箱
        assert "secret-user@example.com" not in out.user_message
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "secret-user@example.com" not in logged
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_admin_alert_actively_notifies_last_admin_session(tmp_path, monkeypatch):
    """P5：熔断等告警除写日志与 /sc doctor 外，主动推送到最近交互过的管理员会话。"""
    sent: list[tuple[str, object]] = []

    class FakeContext:
        async def send_message(self, umo, chain):
            sent.append((umo, chain))

    monkeypatch.setenv("IOS_SHORTCUTS_DATA_DIR", str(tmp_path / "data"))
    p = IosShortcutsPlugin(FakeContext(), make_config())
    await p.initialize()
    try:
        assert p._is_admin(ADMIN) is True
        assert p._last_admin_umo == "testplat:private:admin-1"

        await p._alert_admin("通道 email(aliyun) 连续失败已熔断，请检查凭证")
        assert len(sent) == 1
        umo, chain = sent[0]
        assert umo == "testplat:private:admin-1"
        texts = [getattr(c, "text", "") for c in getattr(chain, "chain", [])]
        assert any("熔断" in t for t in texts)

        # 告警文本同样经过脱敏
        await p._alert_admin("发送给 me@example.com 失败")
        texts2 = [getattr(c, "text", "") for c in getattr(sent[-1][1], "chain", [])]
        assert any("m***@example.com" in t for t in texts2)
        assert all("me@example.com" not in t for t in texts2)
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_exception_from_channel_is_classified_not_crashing(make_plugin):
    p = make_plugin(make_config(advanced__retry_count=0))
    await p.initialize()
    try:
        await p.binder.bind_verified(IDENTITY, "email", "me@example.com")
        boom = FakeChannel(script=[RuntimeError("connection reset by peer")])
        p.channels["email:aliyun"] = boom
        p.delivery._channels = p.channels
        out = await p.dispatcher.handle_text(
            "高德地图 导航到灵隐寺 120.149,30.247", IDENTITY
        )
        assert out.matched and out.delivery is not None and out.delivery.ok is False
        assert out.delivery.error_kind == "network"
        assert "网络" in out.user_message or "网络" in (out.delivery.error or "")
        # 通道异常后插件状态仍正常
        assert p.delivery.stats()["email:aliyun"]["failures"] == 1
    finally:
        await p.terminate()
