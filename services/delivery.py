"""投递调度：通道故障转移、指数退避重试（带抖动）、熔断（半开恢复）、限流与去重。

可靠性要点（P4/P5）：
    - 仅重试可重试错误（网络超时/限频等），认证/配置/模板错误不重试；
    - 重试时沿用同一个 Message.dedup_key（同时作为厂商 OutId / SessionContext）；
    - 通道级熔断：连续失败达阈值打开冷却期，冷却后半开放行一个试探；
    - 全局限日 + 单用户日限 + 单用户冷却 + 每分钟限频；
    - 消息指纹 + TTL 去重，避免重复发送。
"""

from __future__ import annotations

import asyncio
import hashlib
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field

from ..channels.base import Channel, Message, SendResult, classify_exception
from ..core.redact import redact_text
from .binder import Contact

ALERT_CALLBACK = Callable[[str], Awaitable[None] | None]


@dataclass
class DeliveryResult:
    ok: bool = False
    channel: str | None = None
    provider: str | None = None
    provider_msg_id: str | None = None
    error: str | None = None
    error_kind: str | None = None
    attempts: int = 0
    latency_ms: int = 0
    duplicate: bool = False
    tried: list[str] = field(default_factory=list)


@dataclass
class ChannelStat:
    success: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    last_success_ts: float | None = None
    last_failure_ts: float | None = None
    last_error: str | None = None

    def as_dict(self) -> dict:
        return {
            "success": self.success,
            "failures": self.failures,
            "consecutive_failures": self.consecutive_failures,
            "last_success_ts": self.last_success_ts,
            "last_failure_ts": self.last_failure_ts,
            "last_error": self.last_error,
        }


class RateLimiter:
    """滑动窗口限流：全局限日、单用户日限、单用户冷却、每分钟限频。"""

    def __init__(
        self,
        *,
        daily_limit: int = 200,
        user_daily_limit: int = 30,
        cooldown_seconds: int = 10,
        per_minute_limit: int = 0,
        clock=time.time,
    ) -> None:
        self.daily_limit = max(0, int(daily_limit))
        self.user_daily_limit = max(0, int(user_daily_limit))
        self.cooldown_seconds = max(0, int(cooldown_seconds))
        self.per_minute_limit = max(0, int(per_minute_limit))
        self._clock = clock
        self._day: int | None = None
        self._global_day_count = 0
        self._user_day: dict[str, int] = {}
        self._last_sent: dict[str, float] = {}
        self._user_minute: dict[str, deque[float]] = {}

    def _roll_day(self, now: float) -> None:
        day = int(now // 86400)
        if self._day != day:
            self._day = day
            self._global_day_count = 0
            self._user_day.clear()

    def check(self, user_key: str) -> tuple[bool, str]:
        """检查是否允许发送（不消耗配额）。"""
        now = self._clock()
        self._roll_day(now)
        if self.daily_limit and self._global_day_count >= self.daily_limit:
            return (
                False,
                "已达到全局限日发送上限，请明天再试或联系管理员调整 security.daily_limit",
            )
        if (
            self.user_daily_limit
            and self._user_day.get(user_key, 0) >= self.user_daily_limit
        ):
            return False, "您今日的发送次数已达上限，请明天再试"
        last = self._last_sent.get(user_key)
        if self.cooldown_seconds and last is not None:
            elapsed = now - last
            if elapsed < self.cooldown_seconds:
                wait = int(self.cooldown_seconds - elapsed) + 1
                return False, f"操作过于频繁，请 {wait} 秒后再试"
        if self.per_minute_limit:
            window = self._user_minute.get(user_key)
            if window:
                while window and now - window[0] > 60:
                    window.popleft()
                if len(window) >= self.per_minute_limit:
                    return False, "发送过于频繁（每分钟上限），请稍后再试"
        return True, ""

    def consume(self, user_key: str) -> None:
        """记录一次发送消耗。"""
        now = self._clock()
        self._roll_day(now)
        self._global_day_count += 1
        self._user_day[user_key] = self._user_day.get(user_key, 0) + 1
        self._last_sent[user_key] = now
        if self.per_minute_limit:
            window = self._user_minute.setdefault(user_key, deque())
            window.append(now)


class CircuitBreaker:
    """通道级熔断器：closed → open → half_open → closed/open。"""

    def __init__(
        self,
        *,
        fail_threshold: int = 5,
        cooldown_seconds: float = 120.0,
        clock=time.monotonic,
    ) -> None:
        self.fail_threshold = max(1, int(fail_threshold))
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self._clock = clock
        self._state: dict[str, dict] = {}

    def _get(self, name: str) -> dict:
        st = self._state.get(name)
        if st is None:
            st = {"failures": 0, "opened_at": None, "half_open": False}
            self._state[name] = st
        return st

    def state(self, name: str) -> str:
        st = self._get(name)
        if st["opened_at"] is None:
            return "half_open" if st["half_open"] else "closed"
        if self._clock() - st["opened_at"] >= self.cooldown_seconds:
            return "half_open"
        return "open"

    def allow(self, name: str) -> bool:
        """是否允许请求通过（冷却结束进入半开，放行试探请求）。"""
        st = self._get(name)
        if st["opened_at"] is None:
            return True
        if self._clock() - st["opened_at"] >= self.cooldown_seconds:
            st["half_open"] = True
            return True
        return False

    def record_success(self, name: str) -> None:
        st = self._get(name)
        st["failures"] = 0
        st["opened_at"] = None
        st["half_open"] = False

    def record_failure(self, name: str) -> bool:
        """记录失败；返回本次是否刚好触发熔断打开（用于通知管理员）。"""
        st = self._get(name)
        if st["half_open"]:
            # 半开试探失败：立即重新打开
            st["half_open"] = False
            st["opened_at"] = self._clock()
            return False
        st["failures"] += 1
        if st["failures"] >= self.fail_threshold and st["opened_at"] is None:
            st["opened_at"] = self._clock()
            st["half_open"] = False
            return True
        return False

    def reset(self, name: str | None = None) -> None:
        if name is None:
            self._state.clear()
        else:
            self._state.pop(name, None)


class DedupCache:
    """消息指纹 + TTL 去重。"""

    def __init__(self, *, ttl_seconds: float = 300.0, clock=time.monotonic) -> None:
        self.ttl = max(0.0, float(ttl_seconds))
        self._clock = clock
        self._seen: dict[str, float] = {}

    def _prune(self, now: float) -> None:
        if len(self._seen) > 2048:
            for key in [k for k, exp in self._seen.items() if exp <= now]:
                self._seen.pop(key, None)

    def seen(self, fingerprint: str) -> bool:
        if not self.ttl or not fingerprint:
            return False
        now = self._clock()
        exp = self._seen.get(fingerprint)
        if exp is None:
            return False
        if exp <= now:
            self._seen.pop(fingerprint, None)
            return False
        return True

    def add(self, fingerprint: str) -> None:
        if not self.ttl or not fingerprint:
            return
        now = self._clock()
        self._prune(now)
        self._seen[fingerprint] = now + self.ttl

    def discard(self, fingerprint: str) -> None:
        self._seen.pop(fingerprint, None)


class DeliveryService:
    """按配置顺序做通道故障转移 + 重试 + 熔断 + 限流 + 去重。"""

    def __init__(
        self,
        channels: dict[str, Channel],
        order: Iterable[str],
        *,
        limiter: RateLimiter,
        breaker: CircuitBreaker,
        dedup: DedupCache,
        retry_count: int = 2,
        base_delay: float = 0.5,
        max_delay: float = 8.0,
        send_timeout: float = 20.0,
        clock=time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        on_alert: ALERT_CALLBACK | None = None,
        rng: random.Random | None = None,
        initial_stats: dict[str, dict] | None = None,
    ) -> None:
        self._channels = dict(channels or {})
        self._order = [str(k) for k in order]
        self._limiter = limiter
        self._breaker = breaker
        self._dedup = dedup
        self.retry_count = max(0, int(retry_count))
        self.base_delay = max(0.0, float(base_delay))
        self.max_delay = max(0.0, float(max_delay))
        self.send_timeout = max(0.1, float(send_timeout))
        self._clock = clock
        # 统计里的时间戳用「墙上时钟」（epoch 秒），避免 monotonic 被格式化/展示成 1970 年
        self._wall_clock = wall_clock
        self._sleep = sleep
        self._on_alert = on_alert
        self._rng = rng or random.Random()
        self._stats: dict[str, ChannelStat] = {}
        for key, raw in (initial_stats or {}).items():
            if not isinstance(raw, dict):
                continue
            st = ChannelStat(
                success=int(raw.get("success") or 0),
                failures=int(raw.get("failures") or 0),
                consecutive_failures=int(raw.get("consecutive_failures") or 0),
                last_success_ts=raw.get("last_success_ts"),
                last_failure_ts=raw.get("last_failure_ts"),
                last_error=raw.get("last_error"),
            )
            self._stats[str(key)] = st

    # ---------- 查询 ----------
    @property
    def channels(self) -> dict[str, Channel]:
        return self._channels

    @property
    def order(self) -> list[str]:
        return list(self._order)

    @property
    def breaker(self) -> CircuitBreaker:
        return self._breaker

    @property
    def limiter(self) -> RateLimiter:
        return self._limiter

    def stats(self) -> dict[str, dict]:
        names = set(self._stats) | set(self._channels)
        return {n: self._stat(n).as_dict() for n in names}

    def _stat(self, key: str) -> ChannelStat:
        st = self._stats.get(key)
        if st is None:
            st = ChannelStat()
            self._stats[key] = st
        return st

    # ---------- 内部工具 ----------
    def _backoff(self, attempt: int) -> float:
        """指数退避 + 抖动（attempt 从 0 开始）。"""
        raw = self.base_delay * (2**attempt)
        return min(self.max_delay, raw) + self._rng.uniform(
            0, max(0.0, self.base_delay / 2)
        )

    async def _alert(self, text: str) -> None:
        if self._on_alert is None:
            return
        try:
            res = self._on_alert(text)
            if asyncio.iscoroutine(res):
                await res
        except Exception:  # noqa: BLE001, S110
            pass

    @staticmethod
    def fingerprint(message: Message) -> str:
        if not message.dedup_key:
            return ""
        return hashlib.sha256(message.dedup_key.encode("utf-8")).hexdigest()[:24]

    # ---------- 投递 ----------
    async def deliver(
        self,
        contact: Contact,
        message: Message,
        *,
        user_key: str | None = None,
        order: Iterable[str] | None = None,
        bypass_ratelimit: bool = False,
        bypass_dedup: bool = False,
    ) -> DeliveryResult:
        """投递消息：按顺序尝试可用通道，返回最终结果。"""
        user_key = user_key or contact.identity or "anonymous"
        fp = "" if bypass_dedup else self.fingerprint(message)
        if fp and self._dedup.seen(fp):
            return DeliveryResult(
                ok=False,
                duplicate=True,
                error="相同内容已在去重窗口内发送过，已跳过重复发送",
                error_kind="duplicate",
            )

        # 计算本次可尝试的通道序列（有实例 + 有收件目标）
        order_list = [str(k) for k in (order if order is not None else self._order)]
        targets: list[tuple[str, Channel, str]] = []
        for kind in order_list:
            ch = self._channels.get(kind)
            if ch is None:
                continue
            to = contact.target(kind)
            if (kind == "email" or kind.startswith("email:")) and not to:
                continue
            targets.append((kind, ch, to or ""))
        if not targets:
            return DeliveryResult(
                ok=False,
                error="没有可用通道：请管理员运行 /sc setup 配置通道，并确认已绑定收件地址",
                error_kind="config",
            )

        if not bypass_ratelimit:
            allowed, reason = self._limiter.check(user_key)
            if not allowed:
                return DeliveryResult(ok=False, error=reason, error_kind="rate_limit")
            self._limiter.consume(user_key)

        if fp:
            self._dedup.add(fp)

        errors: list[str] = []
        tried: list[str] = []
        total_attempts = 0
        last_kind: str | None = None

        for kind, ch, to in targets:
            if not self._breaker.allow(kind):
                errors.append(f"{ch.provider}: 通道熔断中，已跳过")
                continue
            tried.append(kind)
            result: SendResult | None = None
            for attempt in range(self.retry_count + 1):
                total_attempts += 1
                try:
                    result = await asyncio.wait_for(
                        ch.send(to, message), timeout=self.send_timeout
                    )
                except TimeoutError:
                    result = SendResult(
                        ok=False,
                        error="通道发送超时",
                        error_kind="network",
                        retryable=True,
                    )
                except Exception as exc:  # noqa: BLE001 - 统一错误分类
                    ek, retryable, hint = classify_exception(exc)
                    result = SendResult(
                        ok=False, error=hint, error_kind=ek, retryable=retryable
                    )

                if result.ok:
                    st = self._stat(kind)
                    st.success += 1
                    st.consecutive_failures = 0
                    st.last_success_ts = self._wall_clock()
                    self._breaker.record_success(kind)
                    return DeliveryResult(
                        ok=True,
                        channel=kind,
                        provider=ch.provider,
                        provider_msg_id=result.provider_msg_id,
                        attempts=total_attempts,
                        latency_ms=result.latency_ms,
                        tried=tried,
                    )

                st = self._stat(kind)
                st.failures += 1
                st.consecutive_failures += 1
                st.last_failure_ts = self._wall_clock()
                st.last_error = redact_text(result.error or "未知错误")[:200]
                last_kind = result.error_kind
                if not result.retryable or attempt >= self.retry_count:
                    break
                await self._sleep(self._backoff(attempt))

            # 该通道本轮重试耗尽：记录一次熔断失败
            just_opened = self._breaker.record_failure(kind)
            safe_err = redact_text((result.error if result else "") or "未知错误")[:160]
            errors.append(f"{ch.provider}: {safe_err}")
            if just_opened:
                await self._alert(
                    f"[CarPlay助手] 通道 {kind}({ch.provider}) 连续失败达到阈值，已自动熔断 "
                    f"{int(self._breaker.cooldown_seconds)} 秒。最近错误：{safe_err}"
                )

        if fp:
            # 全部失败：释放去重指纹，允许用户稍后重试
            self._dedup.discard(fp)
        return DeliveryResult(
            ok=False,
            error="；".join(errors) if errors else "发送失败",
            error_kind=last_kind or "unknown",
            attempts=total_attempts,
            tried=tried,
        )
