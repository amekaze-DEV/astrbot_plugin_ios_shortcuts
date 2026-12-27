"""通用 SMTP 邮件通道（aiosmtplib，支持 SSL / STARTTLS）。"""

from __future__ import annotations

import asyncio
import time
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from ..core.redact import redact_text
from .base import (
    Channel,
    ChannelError,
    Message,
    SendResult,
    classify_exception,
    dig_config,
    elapsed_ms,
    lazy_import,
    register_channel,
    render_email_body,
    render_email_html,
)


class SmtpChannel(Channel):
    name = "smtp"
    provider = "smtp"
    kind = "email"
    supports_url = True

    def __init__(self, cfg: dict, *, timeout: float = 10.0) -> None:
        self.cfg = dict(cfg or {})
        self.timeout = float(timeout)

    # ---------- 配置辅助 ----------
    @property
    def host(self) -> str:
        return str(self.cfg.get("host") or "").strip()

    @property
    def port(self) -> int:
        try:
            return int(self.cfg.get("port") or 465)
        except (TypeError, ValueError):
            return 465

    @property
    def security(self) -> str:
        return str(self.cfg.get("security") or "ssl").lower()

    @property
    def from_addr(self) -> str:
        return str(self.cfg.get("from_addr") or self.cfg.get("username") or "").strip()

    @property
    def username(self) -> str:
        return str(self.cfg.get("username") or "").strip()

    @property
    def password(self) -> str:
        return str(self.cfg.get("password") or "")

    def missing_fields(self) -> list[str]:
        missing = []
        if not self.host:
            missing.append("channels.smtp.host")
        if not self.from_addr:
            missing.append("channels.smtp.from_addr")
        if self.security not in ("ssl", "starttls", "none"):
            missing.append("channels.smtp.security")
        return missing

    async def health_check(self) -> tuple[bool, str]:
        missing = self.missing_fields()
        if missing:
            return False, "缺少配置: " + ", ".join(missing)
        return True, f"SMTP 配置就绪（{self.host}:{self.port}/{self.security}）"

    # ---------- 发送 ----------
    def build_message(self, to: str, content: Message) -> EmailMessage:
        msg = EmailMessage()
        from_name = str(self.cfg.get("from_name") or "").strip()
        msg["From"] = (
            formataddr((from_name, self.from_addr)) if from_name else self.from_addr
        )
        msg["To"] = to
        msg["Subject"] = content.subject or "[iOS 快捷指令]"
        msg["Message-ID"] = make_msgid(
            domain=(self.from_addr.split("@")[-1] or "astrbot.local")
        )
        msg.set_content(render_email_body(content))
        msg.add_alternative(content.html or render_email_html(content), subtype="html")
        return msg

    async def send(self, to: str, content: Message) -> SendResult:
        start = time.monotonic()
        missing = self.missing_fields()
        if missing:
            return SendResult(
                ok=False,
                error="SMTP 配置不完整: " + ", ".join(missing),
                error_kind="config",
                retryable=False,
                latency_ms=0,
            )
        try:
            aiosmtplib = lazy_import("aiosmtplib", "aiosmtplib")
        except ChannelError as exc:
            return SendResult(
                ok=False, error=str(exc), error_kind="config", retryable=False
            )

        msg = self.build_message(to, content)
        use_tls = self.security == "ssl"
        start_tls = self.security == "starttls"
        kwargs = {
            "hostname": self.host,
            "port": self.port,
            "username": self.username or None,
            "password": self.password or None,
            "timeout": self.timeout,
            "use_tls": use_tls,
            "start_tls": start_tls,
        }
        try:
            await asyncio.wait_for(
                aiosmtplib.send(msg, **kwargs), timeout=self.timeout + 2
            )
        except TimeoutError:
            return SendResult(
                ok=False,
                error="SMTP 发送超时",
                error_kind="network",
                retryable=True,
                latency_ms=elapsed_ms(start),
            )
        except Exception as exc:  # noqa: BLE001 - 统一分类
            kind, retryable, hint = classify_exception(exc)
            return SendResult(
                ok=False,
                error=hint,
                error_kind=kind,
                retryable=retryable,
                latency_ms=elapsed_ms(start),
            )
        message_id = str(msg.get("Message-ID") or "")
        return SendResult(
            ok=True,
            provider_msg_id=message_id or None,
            latency_ms=elapsed_ms(start),
        )

    def describe(self) -> str:
        return f"smtp({redact_text(self.host)}:{self.port}/{self.security})"


@register_channel("email", "smtp")
def _build_smtp(config, *, timeout: float = 12.0):
    return SmtpChannel(
        dig_config(config, "channels", "smtp", default={}) or {}, timeout=timeout
    )
