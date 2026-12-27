"""阿里云邮件推送 DirectMail 通道（API: SingleSendMail，自由正文，无需模板审核）。"""

from __future__ import annotations

import asyncio
import time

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


class MailAliyunChannel(Channel):
    name = "mail_aliyun"
    provider = "aliyun"
    kind = "email"
    supports_url = True

    def __init__(self, cfg: dict, *, timeout: float = 12.0) -> None:
        self.cfg = dict(cfg or {})
        self.timeout = float(timeout)

    def missing_fields(self) -> list[str]:
        missing = []
        for key in ("access_key_id", "access_key_secret", "account_name"):
            if not str(self.cfg.get(key) or "").strip():
                missing.append(f"channels.mail_aliyun.{key}")
        return missing

    async def health_check(self) -> tuple[bool, str]:
        missing = self.missing_fields()
        if missing:
            return False, "缺少配置: " + ", ".join(missing)
        return True, f"阿里云 DirectMail 配置就绪（{self.cfg.get('account_name')}）"

    def _send_sync(self, to: str, content: Message) -> str:
        """在线程池里执行的同步 SDK 调用。"""
        dm_client_mod = lazy_import(
            "alibabacloud_dm20151123.client", "alibabacloud-dm20151123"
        )
        dm_models = lazy_import(
            "alibabacloud_dm20151123.models", "alibabacloud-dm20151123"
        )
        openapi_models = lazy_import(
            "alibabacloud_tea_openapi.models", "alibabacloud-tea-openapi"
        )

        config = openapi_models.Config(
            access_key_id=str(self.cfg.get("access_key_id")),
            access_key_secret=str(self.cfg.get("access_key_secret")),
            endpoint=str(self.cfg.get("endpoint") or "dm.aliyuncs.com"),
            region_id=str(self.cfg.get("region") or "cn-hangzhou"),
        )
        client = dm_client_mod.Client(config)
        request = dm_models.SingleSendMailRequest(
            account_name=str(self.cfg.get("account_name")),
            address_type=int(self.cfg.get("address_type", 1) or 1),
            reply_to_address=bool(self.cfg.get("reply_to_address", True)),
            to_address=to,
            subject=content.subject or "[iOS 快捷指令]",
            html_body=content.html or render_email_html(content),
            text_body=render_email_body(content),
            from_alias=str(self.cfg.get("from_alias") or "") or None,
        )
        resp = client.single_send_mail(request)
        body = getattr(resp, "body", None)
        return str(getattr(body, "env_id", "") or getattr(body, "request_id", "") or "")

    async def send(self, to: str, content: Message) -> SendResult:
        start = time.monotonic()
        missing = self.missing_fields()
        if missing:
            return SendResult(
                ok=False,
                error="阿里云 DirectMail 配置不完整: " + ", ".join(missing),
                error_kind="config",
                retryable=False,
            )
        try:
            msg_id = await asyncio.wait_for(
                asyncio.to_thread(self._send_sync, to, content),
                timeout=self.timeout,
            )
        except ChannelError as exc:
            return SendResult(
                ok=False, error=str(exc), error_kind="config", retryable=False
            )
        except TimeoutError:
            return SendResult(
                ok=False,
                error="阿里云 DirectMail 发送超时",
                error_kind="network",
                retryable=True,
                latency_ms=elapsed_ms(start),
            )
        except Exception as exc:  # noqa: BLE001
            kind, retryable, hint = classify_exception(exc)
            return SendResult(
                ok=False,
                error=hint,
                error_kind=kind,
                retryable=retryable,
                latency_ms=elapsed_ms(start),
            )
        return SendResult(
            ok=True, provider_msg_id=msg_id or None, latency_ms=elapsed_ms(start)
        )

    def describe(self) -> str:
        return "aliyun_dm(smtp/api)"


@register_channel("email", "aliyun")
def _build_mail_aliyun(config, *, timeout: float = 12.0):
    return MailAliyunChannel(
        dig_config(config, "channels", "mail_aliyun", default={}) or {},
        timeout=timeout,
    )
