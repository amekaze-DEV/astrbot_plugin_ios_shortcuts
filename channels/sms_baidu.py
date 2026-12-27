"""百度智能云短信通道（bce-python-sdk → baidubce.services.sms，模板制）。"""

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


class SmsBaiduChannel(SmsChannelBase):
    name = "sms_baidu"
    provider = "baidu"

    def missing_fields(self) -> list[str]:
        missing = self.common_missing()
        for key in ("access_key_id", "secret_access_key", "signature_id"):
            if not str(self.cfg.get(key) or "").strip():
                missing.append(f"channels.sms_baidu.{key}")
        return missing

    async def health_check(self) -> tuple[bool, str]:
        missing = self.missing_fields()
        if missing:
            return False, "缺少配置: " + ", ".join(missing)
        return True, "百度智能云短信配置就绪（模板变量: " + ",".join(
            self.param_names
        ) + "）"

    def _send_sync(self, to: str, params: dict[str, str]) -> str:
        sms_client_mod = lazy_import(
            "baidubce.services.sms.sms_client", "bce-python-sdk"
        )
        cfg_mod = lazy_import("baidubce.bce_client_configuration", "bce-python-sdk")
        cred_mod = lazy_import("baidubce.auth.bce_credentials", "bce-python-sdk")

        cred = cred_mod.BceCredentials(
            str(self.cfg.get("access_key_id")),
            str(self.cfg.get("secret_access_key")),
        )
        endpoint = str(self.cfg.get("endpoint") or "https://smsv3.bj.baidubce.com")
        config = cfg_mod.BceClientConfiguration(credentials=cred, endpoint=endpoint)
        client = sms_client_mod.SmsClient(config)
        resp = client.send_message(
            signature_id=str(self.cfg.get("signature_id")),
            template_id=self.template_id,
            mobile=to,
            content_var_dict=params,
        )
        if isinstance(resp, dict):
            code = str(resp.get("code", "0") or "0")
            message = str(resp.get("message", "") or "")
            if code.lower() in ("0", "ok", "success", ""):
                return str(resp.get("requestId") or resp.get("request_id") or "")
            kind, retryable, hint = classify_message(code, message)
            raise ChannelError(
                f"{hint}（{code}: {message}）", kind=kind, retryable=retryable
            )
        return ""

    async def send(self, to: str, content: Message) -> SendResult:
        start = time.monotonic()
        missing = self.missing_fields()
        if missing:
            return SendResult(
                ok=False,
                error="百度智能云短信配置不完整: " + ", ".join(missing),
                error_kind="config",
            )
        names, values = self.build_params(content)
        violation = self.url_violation(values)
        if violation:
            return SendResult(
                ok=False, error=violation, error_kind="template", retryable=False
            )
        params = dict(zip(names, values))
        try:
            msg_id = await asyncio.wait_for(
                asyncio.to_thread(self._send_sync, to, params),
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
                error="百度智能云短信发送超时",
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


@register_channel("sms", "baidu")
def _build_sms_baidu(config, *, timeout: float = 12.0):
    return SmsBaiduChannel(
        dig_config(config, "channels", "sms_baidu", default={}) or {},
        dig_config(config, "channels", "sms_common", default={}) or {},
        timeout=timeout,
    )
