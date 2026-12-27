"""邮件服务模块：与具体业务无关的邮件发送能力。

负责：按用户绑定关系解析收件邮箱、构造通用邮件 Message、调用 DeliveryService
完成多服务商优先级降级 / 重试 / 熔断 / 限流 / 去重；承载绑定验证码等系统邮件；
并提供通用 ``send_email`` 入口，供未来扩展非导航类邮件（其它解析结果/通知）直接复用。
导航地址解析与导航邮件内容不在本模块，见 services/navigation.py。
"""

from __future__ import annotations

import logging

from ..channels.base import Message, render_email_html
from ..core.intent import Intent
from .binder import Binder, Contact
from .config_manager import ConfigManager
from .delivery import DeliveryResult, DeliveryService

BRAND = "CarPlay助手"


class MailService:
    """通用邮件发送服务（不感知导航解析逻辑）。"""

    def __init__(
        self,
        binder: Binder,
        delivery: DeliveryService,
        config: ConfigManager,
        *,
        logger: logging.Logger | None = None,
    ) -> None:
        self.binder = binder
        self.delivery = delivery
        self.config = config
        self._logger = logger or logging.getLogger(__name__)

    # ---------- 底层投递 ----------
    async def deliver(
        self,
        contact: Contact,
        message: Message,
        *,
        user_key: str | None = None,
        bypass_dedup: bool = False,
        bypass_ratelimit: bool = False,
    ) -> DeliveryResult:
        """投递已构造好的邮件（多服务商优先级/失败降级由 DeliveryService 负责）。"""
        return await self.delivery.deliver(
            contact,
            message,
            user_key=user_key,
            bypass_dedup=bypass_dedup,
            bypass_ratelimit=bypass_ratelimit,
        )

    async def resolve_contact(
        self, identity: str, target: str | None = None
    ) -> Contact:
        """解析收件联系人：target 显式指定优先，否则使用该用户绑定的邮箱。"""
        binding = await self.binder.get_binding(identity)
        email = target or None
        if binding is not None:
            email = email or binding.email
        return Contact(
            identity=identity,
            email=email,
            shortcut_name=binding.shortcut_name if binding else None,
        )

    # ---------- 通用邮件入口（可扩展其它邮件类型） ----------
    async def send_email(
        self,
        identity: str,
        subject: str,
        text: str,
        *,
        html: str | None = None,
        url: str | None = None,
        url_label: str | None = None,
        intent: Intent | None = None,
        dedup_key: str | None = None,
        labels: dict | None = None,
        target: str | None = None,
        user_key: str | None = None,
        bypass_dedup: bool = False,
        bypass_ratelimit: bool = False,
    ) -> DeliveryResult:
        """向用户绑定邮箱（或指定 target）发送一封任意内容的邮件。

        未来新增非导航类邮件时直接调用本方法即可，无需修改投递/通道代码。
        """
        contact = await self.resolve_contact(identity, target)
        message = Message(
            subject=subject,
            text=text,
            html=html,
            url=url,
            url_label=url_label,
            intent=intent,
            dedup_key=dedup_key,
            labels=dict(labels or {}),
        )
        if message.html is None and url:
            message.html = render_email_html(message)
        return await self.deliver(
            contact,
            message,
            user_key=user_key or f"mail:{identity}",
            bypass_dedup=bypass_dedup,
            bypass_ratelimit=bypass_ratelimit,
        )

    # ---------- 系统邮件 ----------
    async def send_verification_code(
        self, identity: str, target: str, code: str
    ) -> DeliveryResult:
        """发送绑定验证码邮件（不参与去重，使用独立限流 key）。"""
        ttl_min = max(
            1, self.config.get_int("security.bind_code_ttl_seconds", 600) // 60
        )
        subject = f"[{BRAND}] 绑定验证码"
        text = (
            f"您的绑定验证码是 {code}，{ttl_min} 分钟内有效。\n"
            "如非本人操作请忽略本邮件，切勿将验证码泄露给他人。"
        )
        html = (
            '<div style="font-family:-apple-system,sans-serif;font-size:15px;line-height:1.6">'
            f"<h3>{subject}</h3><p>{text.replace(chr(10), '<br>')}</p>"
            f'<p style="font-size:26px;font-weight:700;letter-spacing:4px">{code}</p></div>'
        )
        message = Message(
            subject=subject, text=text, html=html, url=None, intent=None, dedup_key=None
        )
        contact = Contact(identity=identity, email=target)
        return await self.deliver(
            contact,
            message,
            user_key=f"bind:{identity}",
            bypass_dedup=True,
        )
