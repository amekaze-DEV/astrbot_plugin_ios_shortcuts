"""投递可靠性测试（P4/P5）：重试、抖动退避、故障转移、熔断半开、限流、去重、统计。"""

from __future__ import annotations

import asyncio

import pytest
from astrbot_plugin_ios_shortcuts.channels.base import Message, SendResult
from astrbot_plugin_ios_shortcuts.services.binder import Contact
from astrbot_plugin_ios_shortcuts.services.delivery import (
    CircuitBreaker,
    DedupCache,
    DeliveryService,
    RateLimiter,
)

from tests.conftest import FakeChannel, sample_intent


def make_msg(dedup_key: str | None = "dk-1") -> Message:
    return Message(
        subject="测试主题",
        text="测试正文",
        url="iosamap://navi?sourceApplication=astrbot&lat=30.247&lon=120.149&dev=0",
        intent=sample_intent(),
        dedup_key=dedup_key,
    )


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def build_service(
    channels,
    order,
    *,
    clock=None,
    sleep=None,
    limiter=None,
    breaker=None,
    dedup=None,
    retry_count=2,
    on_alert=None,
    send_timeout=5.0,
):
    clock = clock or FakeClock()
    sleeps: list[float] = []

    async def fake_sleep(seconds: float):
        sleeps.append(seconds)
        if clock:
            clock.advance(seconds)

    return (
        DeliveryService(
            channels,
            order,
            # 测试默认不启用冷却（冷却专项测试自行传入 limiter）
            limiter=limiter
            or RateLimiter(
                daily_limit=0, user_daily_limit=0, cooldown_seconds=0, clock=clock
            ),
            breaker=breaker or CircuitBreaker(clock=clock),
            dedup=dedup or DedupCache(clock=clock),
            retry_count=retry_count,
            sleep=sleep if sleep is not None else fake_sleep,
            clock=clock,
            on_alert=on_alert,
            send_timeout=send_timeout,
        ),
        clock,
        sleeps,
    )


@pytest.mark.asyncio
async def test_retry_with_backoff_and_same_dedup_key():
    results = [
        SendResult(ok=False, error="timeout", error_kind="network", retryable=True),
        SendResult(ok=False, error="timeout", error_kind="network", retryable=True),
        SendResult(ok=True, provider_msg_id="OK-1", latency_ms=5),
    ]
    ch = FakeChannel(script=results)
    svc, _clock, sleeps = build_service({"email": ch}, ["email"])
    contact = Contact(identity="u1", email="me@example.com")
    res = await svc.deliver(contact, make_msg())
    assert res.ok is True
    assert res.provider_msg_id == "OK-1"
    assert res.attempts == 3
    assert len(ch.calls) == 3
    # 重试沿用同一个 dedup_key（= 厂商 OutId / SessionContext）
    assert {msg.dedup_key for _, msg in ch.calls} == {"dk-1"}
    assert len(sleeps) == 2
    # 指数退避 + 抖动：第二次等待不小于第一次的基础值
    assert sleeps[0] > 0 and sleeps[1] >= sleeps[0]


@pytest.mark.asyncio
async def test_non_retryable_does_not_retry_and_fails_over():
    email = FakeChannel(
        name="e",
        provider="primary_provider",
        kind="email",
        script=[
            SendResult(
                ok=False, error="模板未通过", error_kind="template", retryable=False
            ),
        ],
    )
    backup = FakeChannel(
        name="b",
        provider="backup_provider",
        kind="backup",
        script=[
            SendResult(
                ok=False, error="模板未通过", error_kind="template", retryable=False
            ),
        ],
    )
    svc, _clock, sleeps = build_service(
        {"email": email, "backup": backup}, ["email", "backup"]
    )
    contact = Contact(identity="u1", email="me@example.com")
    res = await svc.deliver(contact, make_msg())
    assert res.ok is False
    assert len(email.calls) == 1  # 不可重试错误不重试
    assert len(backup.calls) == 1  # 故障转移到下一通道
    assert res.tried == ["email", "backup"]
    assert res.error_kind == "template"
    assert "primary_provider" in res.error and "backup_provider" in res.error
    assert sleeps == []


@pytest.mark.asyncio
async def test_failover_to_backup_after_retries_and_provider_id():
    email = FakeChannel(
        name="e",
        provider="primary_provider",
        script=[
            SendResult(
                ok=False, error="网络超时", error_kind="network", retryable=True
            ),
        ]
        * 3,
    )
    backup = FakeChannel(
        name="b",
        provider="backup_provider",
        kind="backup",
        script=[
            SendResult(ok=True, provider_msg_id="BACKUP-9", latency_ms=3),
        ],
    )
    svc, _clock, _sleeps = build_service(
        {"email": email, "backup": backup}, ["email", "backup"], retry_count=2
    )
    contact = Contact(identity="u1", email="me@example.com")
    res = await svc.deliver(contact, make_msg())
    assert res.ok is True
    assert res.channel == "backup" and res.provider == "backup_provider"
    assert res.attempts == 4  # email 3 次 + backup 1 次
    assert res.tried == ["email", "backup"]
    assert len(email.calls) == 3 and len(backup.calls) == 1


@pytest.mark.asyncio
async def test_breaker_opens_skips_and_half_open_recovers():
    clock = FakeClock()
    breaker = CircuitBreaker(fail_threshold=2, cooldown_seconds=60.0, clock=clock)
    alerts: list[str] = []

    async def on_alert(text: str):
        alerts.append(text)

    email = FakeChannel(
        name="e",
        provider="primary_provider",
        script=[
            SendResult(
                ok=False, error="timeout", error_kind="network", retryable=False
            ),  # 第 1 次投递失败（第 1 次失败）
            SendResult(
                ok=False, error="timeout", error_kind="network", retryable=False
            ),  # 第 2 次投递失败 → 打开熔断
            SendResult(ok=True, provider_msg_id="RECOVERED"),  # 冷却后半开试探成功
        ],
    )
    svc, _, _ = build_service(
        {"email": email},
        ["email"],
        clock=clock,
        breaker=breaker,
        retry_count=0,
        on_alert=on_alert,
    )
    contact = Contact(identity="u1", email="me@example.com")

    r1 = await svc.deliver(contact, make_msg(dedup_key="k1"))
    assert r1.ok is False and breaker.state("email") == "closed"
    r2 = await svc.deliver(contact, make_msg(dedup_key="k2"))
    assert r2.ok is False and breaker.state("email") == "open"
    assert len(alerts) == 1 and "熔断" in alerts[0]

    # 熔断期间直接跳过，不调用通道
    r3 = await svc.deliver(contact, make_msg(dedup_key="k3"))
    assert r3.ok is False and "熔断" in r3.error
    assert len(email.calls) == 2

    # 冷却结束 → 半开放行一次试探
    clock.advance(61)
    assert breaker.state("email") == "half_open"
    r4 = await svc.deliver(contact, make_msg(dedup_key="k4"))
    assert r4.ok is True and r4.provider_msg_id == "RECOVERED"
    assert breaker.state("email") == "closed"
    assert len(email.calls) == 3


@pytest.mark.asyncio
async def test_breaker_half_open_failure_reopens_immediately():
    clock = FakeClock()
    breaker = CircuitBreaker(fail_threshold=1, cooldown_seconds=30.0, clock=clock)
    assert breaker.allow("email") is True
    assert breaker.record_failure("email") is True  # 打开
    assert breaker.allow("email") is False
    clock.advance(31)
    assert breaker.allow("email") is True  # 半开放行试探
    assert breaker.state("email") == "half_open"
    # 试探失败 → 立即重新打开
    assert breaker.record_failure("email") is False
    assert breaker.state("email") == "open"
    assert breaker.allow("email") is False
    breaker.reset("email")
    assert breaker.state("email") == "closed" and breaker.allow("email") is True


@pytest.mark.asyncio
async def test_rate_limiter_daily_user_cooldown_and_minute():
    clock = FakeClock(1_700_000_000.0)
    limiter = RateLimiter(
        daily_limit=3,
        user_daily_limit=2,
        cooldown_seconds=10,
        per_minute_limit=5,
        clock=clock,
    )
    assert limiter.check("u1") == (True, "")
    limiter.consume("u1")
    ok, reason = limiter.check("u1")
    assert ok is False and "频繁" in reason  # 冷却中
    clock.advance(11)
    ok, _ = limiter.check("u1")
    assert ok is True
    limiter.consume("u1")
    clock.advance(11)
    ok, reason = limiter.check("u1")
    assert ok is False and "上限" in reason  # 单用户日限 2

    # 另一用户消耗全局额度，触发全局限日 3
    assert limiter.check("u2") == (True, "")
    limiter.consume("u2")
    ok, reason = limiter.check("u3")
    assert ok is False and "全局" in reason

    # 次日清零
    clock.advance(86400)
    assert limiter.check("u1") == (True, "")


def test_rate_limiter_per_minute_window():
    clock = FakeClock(1000.0)
    limiter = RateLimiter(
        daily_limit=0,
        user_daily_limit=0,
        cooldown_seconds=0,
        per_minute_limit=2,
        clock=clock,
    )
    for _ in range(2):
        assert limiter.check("u")[0] is True
        limiter.consume("u")
    assert limiter.check("u")[0] is False
    clock.advance(61)
    assert limiter.check("u")[0] is True


@pytest.mark.asyncio
async def test_delivery_rate_limit_integration():
    clock = FakeClock()
    limiter = RateLimiter(
        daily_limit=10, user_daily_limit=10, cooldown_seconds=30, clock=clock
    )
    ch = FakeChannel()
    svc, _, _ = build_service({"email": ch}, ["email"], clock=clock, limiter=limiter)
    contact = Contact(identity="u1", email="me@example.com")
    assert (await svc.deliver(contact, make_msg("a"))).ok is True
    second = await svc.deliver(contact, make_msg("b"))
    assert second.ok is False and second.error_kind == "rate_limit"
    assert len(ch.calls) == 1


@pytest.mark.asyncio
async def test_dedup_blocks_duplicate_and_expires_and_releases_on_failure():
    clock = FakeClock()
    dedup = DedupCache(ttl_seconds=60, clock=clock)
    ch = FakeChannel()
    svc, _, _ = build_service({"email": ch}, ["email"], clock=clock, dedup=dedup)
    contact = Contact(identity="u1", email="me@example.com")

    first = await svc.deliver(contact, make_msg("same-key"))
    assert first.ok is True
    dup = await svc.deliver(contact, make_msg("same-key"))
    assert dup.ok is False and dup.duplicate is True
    assert len(ch.calls) == 1

    # TTL 过期后可再次发送
    clock.advance(61)
    third = await svc.deliver(contact, make_msg("same-key"))
    assert third.ok is True and len(ch.calls) == 2

    # 全部失败后释放指纹，允许立即重试
    clock.advance(61)
    fail_ch = FakeChannel(
        script=[
            SendResult(
                ok=False, error="auth failed", error_kind="auth", retryable=False
            )
        ]
    )
    svc2, _, _ = build_service(
        {"email": fail_ch}, ["email"], clock=clock, dedup=dedup, retry_count=0
    )
    r_fail = await svc2.deliver(contact, make_msg("retry-key"))
    assert r_fail.ok is False
    fail_ch.script = []
    r_retry = await svc2.deliver(contact, make_msg("retry-key"))
    assert r_retry.ok is True


@pytest.mark.asyncio
async def test_no_available_channel_and_missing_target():
    svc, _, _ = build_service({}, ["email"])
    res = await svc.deliver(Contact(identity="u1", email="me@example.com"), make_msg())
    assert res.ok is False and res.error_kind == "config"
    assert "没有可用通道" in res.error

    ch = FakeChannel()
    svc2, _, _ = build_service({"email": ch}, ["email"])
    res2 = await svc2.deliver(Contact(identity="u1"), make_msg())
    assert res2.ok is False and res2.error_kind == "config"
    assert len(ch.calls) == 0


@pytest.mark.asyncio
async def test_send_timeout_is_wrapped_as_network_retryable():
    class SlowChannel(FakeChannel):
        async def send(self, to, content):
            self.calls.append((to, content))
            await asyncio.sleep(5)
            return SendResult(ok=True)

    ch = SlowChannel()
    svc, _, sleeps = build_service(
        {"email": ch}, ["email"], retry_count=1, send_timeout=0.05
    )
    res = await svc.deliver(Contact(identity="u1", email="me@example.com"), make_msg())
    assert res.ok is False
    assert res.error_kind == "network"
    assert len(ch.calls) == 2  # 超时后可重试
    assert len(sleeps) == 1


@pytest.mark.asyncio
async def test_stats_track_and_mask_errors():
    ch = FakeChannel(
        script=[
            SendResult(
                ok=False,
                error="发往 13800001111 失败",
                error_kind="network",
                retryable=False,
            ),
            SendResult(ok=True, provider_msg_id="M1", latency_ms=2),
        ]
    )
    svc, _, _ = build_service({"email": ch}, ["email"])
    contact = Contact(identity="u1", email="me@example.com")
    await svc.deliver(contact, make_msg("k1"))
    await svc.deliver(contact, make_msg("k2"))
    st = svc.stats()["email"]
    assert st["success"] == 1 and st["failures"] == 1
    assert st["consecutive_failures"] == 0
    assert st["last_success_ts"] is not None
    # 统计里的最近错误已脱敏
    assert "13800001111" not in (st["last_error"] or "")
    assert "138****1111" in (st["last_error"] or "")
