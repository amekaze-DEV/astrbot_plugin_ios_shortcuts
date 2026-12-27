"""消息调度（编排层）：导航解析（NavigationService） → 绑定检查 → 邮件发送（MailService） → 回执。

职责边界：
    - 导航地址解析、深链生成与「导航邮件」内容构建 → services/navigation.py；
    - 通用邮件发送（通道选择/降级/重试/熔断/限流/去重、验证码/测试邮件） → services/mail_service.py；
    - 本模块只负责串起二者并处理 IM 交互策略（群聊开关、自动触发、未绑定提示、去重回执）。
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass

from ..channels.base import Message
from ..core.intent import APP_LABELS, TYPE_LABELS, Intent, display_name
from ..core.redact import redact_text
from ..rules.base import RuleRegistry, ShortLinkResolver
from .ai_fallback import AiLocationParser
from .binder import Binder, Contact
from .config_manager import ConfigManager
from .delivery import DeliveryResult, DeliveryService
from .mail_service import MailService
from .navigation import NavigationService


@dataclass
class HandleOutcome:
    matched: bool = False
    rule: str | None = None
    intent: Intent | None = None
    deep_link: str | None = None
    delivery: DeliveryResult | None = None
    user_message: str = ""
    needs_bind: bool = False
    error: str | None = None
    trace_id: str = ""


class Dispatcher:
    def __init__(
        self,
        registry: RuleRegistry,
        resolver: ShortLinkResolver | None,
        binder: Binder,
        delivery: DeliveryService,
        config: ConfigManager,
        *,
        clock=time.time,
        logger: logging.Logger | None = None,
        ai_parser: AiLocationParser | None = None,
    ) -> None:
        self.registry = registry
        self.resolver = resolver
        self.binder = binder
        self.delivery = delivery
        self.config = config
        self._clock = clock
        self._logger = logger or logging.getLogger(__name__)
        # 两个职责模块：导航解析（含 AI 兜底）与邮件发送互不依赖，由本编排层组合
        self.navigation = NavigationService(
            registry,
            resolver,
            config,
            logger=self._logger,
            ai_parser=ai_parser,
        )
        self.mail = MailService(binder, delivery, config, logger=self._logger)

    # ---------- 导航模块委托（兼容既有调用方） ----------
    async def parse_text(
        self, text: str, *, umo: str | None = None
    ) -> tuple[Intent | None, str | None, str | None]:
        """解析文本/链接为 Intent。返回 (intent, error, rule_name)。"""
        return await self.navigation.parse_text(text, umo=umo)

    def build_url(self, intent: Intent) -> str:
        """生成目标 App 对应的 iOS 功能 URL（Deep Link，如 iosamap://…）。"""
        return self.navigation.build_url(intent)

    async def parse_only(
        self, text: str, *, umo: str | None = None
    ) -> tuple[Intent | None, str | None, str | None]:
        """仅解析并生成 iOS 功能 URL，不发送（/sc parse 用）。"""
        return await self.navigation.parse_only(text, umo=umo)

    def build_message(
        self, intent: Intent, contact: Contact, shortcut_name: str | None = None
    ) -> Message:
        """构建导航邮件消息（委托导航模块）。"""
        return self.navigation.build_message(intent, contact, shortcut_name)

    # ---------- 自动处理（编排） ----------
    async def handle_text(
        self,
        text: str,
        identity: str,
        *,
        is_private: bool = True,
        mentioned: bool = False,
        is_admin: bool = False,
        umo: str | None = None,
    ) -> HandleOutcome:
        """处理一条 IM 消息（非指令）。

        命中受支持地图规则 → 按来源 App 生成导航链接；未命中但像位置分享/地址且开启
        AI 兜底 → 交给 AI 解析并转写为默认导航 App 路线规划链接；其余消息静默忽略。
        """
        trace_id = uuid.uuid4().hex[:8]
        body = (text or "").strip()
        if not body:
            return HandleOutcome(trace_id=trace_id)
        has_rules = bool(self.registry.candidates(body))
        if not has_rules and not self.navigation.ai_eligible(body):
            return HandleOutcome(trace_id=trace_id)

        # 群聊限制（导航模块的触发策略）
        if not is_private:
            if not self.config.get_bool("navigation.group_enabled", False):
                return HandleOutcome(trace_id=trace_id)
            if (
                self.config.get_bool("navigation.group_require_at", True)
                and not mentioned
            ):
                return HandleOutcome(trace_id=trace_id)

        need_bind_msg = (
            "您还未绑定收件邮箱。请先发送：/sc bind 你的邮箱\n"
            "（例如 /sc bind name@example.com，按提示输入验证码完成绑定）"
        )
        # 仅 AI 兜底的输入：先查绑定再调用模型，避免未绑定用户浪费 AI 调用
        if not has_rules:
            binding = await self.binder.get_binding(identity)
            if binding is None or not binding.is_bound:
                return HandleOutcome(
                    matched=True,
                    needs_bind=True,
                    user_message=need_bind_msg,
                    trace_id=trace_id,
                )

        intent, error, rule_name = await self.navigation.parse_text(body, umo=umo)
        if intent is None:
            self._logger.info(
                "trace=%s rule=%s parse_failed error=%s",
                trace_id,
                rule_name,
                redact_text(error or ""),
            )
            return HandleOutcome(
                matched=True,
                rule=rule_name,
                error=error,
                user_message=f"未能解析这条分享（{redact_text(error or '未知原因')}）。请发送地图 App 里的完整分享链接或文本。",
                trace_id=trace_id,
            )

        if has_rules:
            binding = await self.binder.get_binding(identity)
            if binding is None or not binding.is_bound:
                return HandleOutcome(
                    matched=True,
                    rule=rule_name,
                    intent=intent,
                    needs_bind=True,
                    user_message=need_bind_msg,
                    trace_id=trace_id,
                )

        if not self.config.get_bool("navigation.auto_trigger", True) and not is_admin:
            return HandleOutcome(
                matched=True,
                rule=rule_name,
                intent=intent,
                user_message="自动触发已关闭（管理员可执行 /sc config set navigation.auto_trigger true 开启），本次未发送。可用 /sc parse 手动解析。",
                trace_id=trace_id,
            )

        contact = binding.to_contact()
        try:
            message = self.navigation.build_message(intent, contact)
        except ValueError as exc:
            return HandleOutcome(
                matched=True,
                rule=rule_name,
                intent=intent,
                error=str(exc),
                user_message=f"生成地图链接失败：{redact_text(str(exc))}",
                trace_id=trace_id,
            )
        result = await self.mail.deliver(contact, message, user_key=identity)
        target_kind = result.channel or (
            self.delivery.order[0] if self.delivery.order else "email"
        )
        if result.ok:
            masked = contact.describe(target_kind)
            msg = f"已解析为「{APP_LABELS.get(intent.app, intent.app)}·{TYPE_LABELS.get(intent.type, intent.type)} → {display_name(intent)}」，并已发送到 {masked}，请在 iPhone 上查收并点击链接直接打开地图 App。"
        elif result.duplicate:
            msg = "这条分享刚刚已经发送过，已跳过重复发送（去重窗口内不会重复扣费）。"
        else:
            msg = f"解析成功但发送失败：{redact_text(result.error or '未知错误')}"
        self._logger.info(
            "trace=%s rule=%s app=%s type=%s channel=%s ok=%s attempts=%s latency_ms=%s error=%s",
            trace_id,
            rule_name,
            intent.app,
            intent.type,
            result.channel or "-",
            result.ok,
            result.attempts,
            result.latency_ms,
            redact_text(result.error or "") if not result.ok else "",
        )
        return HandleOutcome(
            matched=True,
            rule=rule_name,
            intent=intent,
            deep_link=message.url,
            delivery=result,
            user_message=msg,
            error=None if result.ok else result.error,
            trace_id=trace_id,
        )

    # ---------- 系统邮件（委托邮件服务模块） ----------
    async def send_verification_code(
        self, identity: str, target: str, code: str
    ) -> DeliveryResult:
        return await self.mail.send_verification_code(identity, target, code)

    async def send_test_message(
        self, identity: str, target: str | None = None
    ) -> DeliveryResult:
        """向自己绑定的邮箱（或指定 target）发送一条导航示例测试消息。"""
        contact = await self.mail.resolve_contact(identity, target)
        message = self.navigation.build_test_message(contact, contact.shortcut_name)
        return await self.mail.deliver(
            contact,
            message,
            user_key=f"test:{identity}",
            bypass_dedup=True,
        )
