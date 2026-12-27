"""腾讯云邮件推送 SES 通道（API: SendEmail，默认模板制，需要先申请邮件模板）。"""

from __future__ import annotations

import asyncio
import json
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
)


class MailTencentChannel(Channel):
    name = "mail_tencent"
    provider = "tencent"
    kind = "email"
    supports_url = True

    def __init__(self, cfg: dict, *, timeout: float = 12.0) -> None:
        self.cfg = dict(cfg or {})
        self.timeout = float(timeout)

    def missing_fields(self) -> list[str]:
        missing = []
        for key in (
            "secret_id",
            "secret_key",
            "region",
            "from_email_address",
            "template_id",
        ):
            if not str(self.cfg.get(key) or "").strip():
                missing.append(f"channels.mail_tencent.{key}")
        return missing

    async def health_check(self) -> tuple[bool, str]:
        missing = self.missing_fields()
        if missing:
            return False, "缺少配置: " + ", ".join(missing)
        return True, f"腾讯云 SES 配置就绪（{self.cfg.get('from_email_address')}）"

    def _template_data(self, content: Message) -> str:
        intent = content.intent
        data = {
            "subject": content.subject or "",
            "summary": content.text or "",
            "url": content.url or "",
            "name": (intent.name if intent and intent.name else "") or "",
        }
        return json.dumps(data, ensure_ascii=False)

    def _send_sync(self, to: str, content: Message) -> str:
        credential_mod = lazy_import(
            "tencentcloud.common.credential", "tencentcloud-sdk-python-ses"
        )
        ses_client_mod = lazy_import(
            "tencentcloud.ses.v20201002.ses_client", "tencentcloud-sdk-python-ses"
        )
        ses_models = lazy_import(
            "tencentcloud.ses.v20201002.models", "tencentcloud-sdk-python-ses"
        )

        cred = credential_mod.Credential(
            str(self.cfg.get("secret_id")),
            str(self.cfg.get("secret_key")),
        )
        client = ses_client_mod.SesClient(
            cred, str(self.cfg.get("region") or "ap-guangzhou")
        )
        req = ses_models.SendEmailRequest()
        req.FromEmailAddress = str(self.cfg.get("from_email_address"))
        req.Destination = [to]
        req.Subject = content.subject or "[iOS 快捷指令]"
        req.Template = ses_models.Template(
            template_id=str(self.cfg.get("template_id")),
            template_data=self._template_data(content),
        )
        req.TriggerType = 1  # 触发类邮件
        resp = client.SendEmail(req)
        return str(getattr(resp, "RequestId", "") or "")

    async def send(self, to: str, content: Message) -> SendResult:
        start = time.monotonic()
        missing = self.missing_fields()
        if missing:
            hint = ""
            if "channels.mail_tencent.template_id" in missing:
                hint = "（SES 默认仅支持模板发信：请在控制台申请邮件模板，模板变量需包含 url、subject、summary、name）"
            return SendResult(
                ok=False,
                error="腾讯云 SES 配置不完整: " + ", ".join(missing) + hint,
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
                error="腾讯云 SES 发送超时",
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
        return "tencent_ses(template)"


@register_channel("email", "tencent")
def _build_mail_tencent(config, *, timeout: float = 12.0):
    return MailTencentChannel(
        dig_config(config, "channels", "mail_tencent", default={}) or {},
        timeout=timeout,
    )
