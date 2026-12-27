"""腾讯云短信通道（tencentcloud-sdk-python-sms，模板制）。"""

from __future__ import annotations

import asyncio
import time

from .base import (
    ChannelError,
    Message,
    SendResult,
    classify_exception,
    classify_message,
    dig_config,
    elapsed_ms,
    lazy_import,
    register_channel,
)
from .sms_common import SmsChannelBase


def normalize_phone_e164(phone: str) -> str:
    """腾讯云要求 E.164 格式（+86...）。"""
    s = str(phone or "").strip().replace(" ", "").replace("-", "")
    if s.startswith("+"):
        return s
    if s.startswith("86") and len(s) == 13:
        return "+" + s
    return "+86" + s if len(s) == 11 else s


class SmsTencentChannel(SmsChannelBase):
    name = "sms_tencent"
    provider = "tencent"

    def missing_fields(self) -> list[str]:
        missing = self.common_missing()
        for key in ("secret_id", "secret_key", "sdk_app_id"):
            if not str(self.cfg.get(key) or "").strip():
                missing.append(f"channels.sms_tencent.{key}")
        return missing

    async def health_check(self) -> tuple[bool, str]:
        missing = self.missing_fields()
        if missing:
            return False, "缺少配置: " + ", ".join(missing)
        return True, "腾讯云短信配置就绪（模板变量: " + ",".join(
            self.param_names
        ) + "）"

    def _send_sync(self, to: str, params: list[str], session_ctx: str | None) -> str:
        credential_mod = lazy_import(
            "tencentcloud.common.credential", "tencentcloud-sdk-python-sms"
        )
        sms_client_mod = lazy_import(
            "tencentcloud.sms.v20210111.sms_client", "tencentcloud-sdk-python-sms"
        )
        models = lazy_import(
            "tencentcloud.sms.v20210111.models", "tencentcloud-sdk-python-sms"
        )

        cred = credential_mod.Credential(
            str(self.cfg.get("secret_id")),
            str(self.cfg.get("secret_key")),
        )
        client = sms_client_mod.SmsClient(
            cred, str(self.cfg.get("region") or "ap-guangzhou")
        )
        req = models.SendSmsRequest()
        req.SmsSdkAppId = str(self.cfg.get("sdk_app_id"))
        req.SignName = self.sign_name
        req.TemplateId = self.template_id
        req.PhoneNumberSet = [normalize_phone_e164(to)]
        req.TemplateParamSet = params
        req.SessionContext = session_ctx or ""
        resp = client.SendSms(req)
        statuses = getattr(resp, "SendStatusSet", None) or []
        if statuses:
            st = statuses[0]
            code = str(getattr(st, "Code", "") or "")
            message = str(getattr(st, "Message", "") or "")
            serial = str(getattr(st, "SerialNo", "") or "")
            if code == "Ok":
                return serial
            kind, retryable, hint = classify_message(code, message)
            raise ChannelError(
                f"{hint}（{code}: {message}）", kind=kind, retryable=retryable
            )
        return str(getattr(resp, "RequestId", "") or "")

    async def send(self, to: str, content: Message) -> SendResult:
        start = time.monotonic()
        missing = self.missing_fields()
        if missing:
            return SendResult(
                ok=False,
                error="腾讯云短信配置不完整: " + ", ".join(missing),
                error_kind="config",
            )
        _, values = self.build_params(content)
        violation = self.url_violation(values)
        if violation:
            return SendResult(
                ok=False, error=violation, error_kind="template", retryable=False
            )
        try:
            msg_id = await asyncio.wait_for(
                asyncio.to_thread(self._send_sync, to, values, content.dedup_key),
                timeout=self.timeout,
            )
        except ChannelError as exc:
            return SendResult(
                ok=False,
                error=str(exc),
                error_kind=exc.kind,
                retryable=exc.retryable,
                latency_ms=elapsed_ms(start),
            )
        except TimeoutError:
            return SendResult(
                ok=False,
                error="腾讯云短信发送超时",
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


@register_channel("sms", "tencent")
def _build_sms_tencent(config, *, timeout: float = 12.0):
    return SmsTencentChannel(
        dig_config(config, "channels", "sms_tencent", default={}) or {},
        dig_config(config, "channels", "sms_common", default={}) or {},
        timeout=timeout,
    )
