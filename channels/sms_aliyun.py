"""阿里云短信通道（alibabacloud-dysmsapi20170525，模板制）。"""

from __future__ import annotations

import asyncio
import json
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


class SmsAliyunChannel(SmsChannelBase):
    name = "sms_aliyun"
    provider = "aliyun"

    def missing_fields(self) -> list[str]:
        missing = self.common_missing()
        for key in ("access_key_id", "access_key_secret"):
            if not str(self.cfg.get(key) or "").strip():
                missing.append(f"channels.sms_aliyun.{key}")
        return missing

    async def health_check(self) -> tuple[bool, str]:
        missing = self.missing_fields()
        if missing:
            return False, "缺少配置: " + ", ".join(missing)
        return True, "阿里云短信配置就绪（模板变量: " + ",".join(
            self.param_names
        ) + "）"

    def _send_sync(self, to: str, params: dict[str, str], out_id: str | None) -> str:
        client_mod = lazy_import(
            "alibabacloud_dysmsapi20170525.client", "alibabacloud-dysmsapi20170525"
        )
        models = lazy_import(
            "alibabacloud_dysmsapi20170525.models", "alibabacloud-dysmsapi20170525"
        )
        openapi_models = lazy_import(
            "alibabacloud_tea_openapi.models", "alibabacloud-tea-openapi"
        )

        config = openapi_models.Config(
            access_key_id=str(self.cfg.get("access_key_id")),
            access_key_secret=str(self.cfg.get("access_key_secret")),
            endpoint=str(self.cfg.get("endpoint") or "dysmsapi.aliyuncs.com"),
            region_id=str(self.cfg.get("region") or "cn-hangzhou"),
        )
        client = client_mod.Client(config)
        request = models.SendSmsRequest(
            phone_numbers=to,
            sign_name=self.sign_name,
            template_code=self.template_id,
            template_param=json.dumps(params, ensure_ascii=False),
            out_id=out_id or None,
        )
        resp = client.send_sms(request)
        body = getattr(resp, "body", None)
        code = str(getattr(body, "code", "") or "")
        message = str(getattr(body, "message", "") or "")
        biz_id = str(
            getattr(body, "biz_id", "") or getattr(body, "request_id", "") or ""
        )
        if code.upper() == "OK":
            return biz_id
        kind, retryable, hint = classify_message(code, message)
        raise ChannelError(
            f"{hint}（{code}: {message}）", kind=kind, retryable=retryable
        )

    async def send(self, to: str, content: Message) -> SendResult:
        start = time.monotonic()
        missing = self.missing_fields()
        if missing:
            return SendResult(
                ok=False,
                error="阿里云短信配置不完整: " + ", ".join(missing),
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
                asyncio.to_thread(self._send_sync, to, params, content.dedup_key),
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
                error="阿里云短信发送超时",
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


@register_channel("sms", "aliyun")
def _build_sms_aliyun(config, *, timeout: float = 12.0):
    return SmsAliyunChannel(
        dig_config(config, "channels", "sms_aliyun", default={}) or {},
        dig_config(config, "channels", "sms_common", default={}) or {},
        timeout=timeout,
    )
