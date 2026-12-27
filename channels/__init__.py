"""channels 包：通道接口、邮件/短信/推送通道实现与工厂函数。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .base import (
    ERROR_KINDS,
    Channel,
    ChannelError,
    Message,
    SendResult,
    classify_exception,
    classify_message,
    contains_url,
    lazy_import,
    render_email_body,
    render_email_html,
)
from .mail_aliyun import MailAliyunChannel
from .mail_tencent import MailTencentChannel
from .push_bark import BarkChannel
from .sms_aliyun import SmsAliyunChannel
from .sms_baidu import SmsBaiduChannel
from .sms_common import SmsChannelBase
from .sms_tencent import SmsTencentChannel
from .smtp import SmtpChannel


def _dig(data: Any, *keys: str, default: Any = None) -> Any:
    cur = data
    for key in keys:
        if cur is None:
            return default
        try:
            if isinstance(cur, Mapping):
                cur = cur.get(key)
            else:
                cur = getattr(cur, key, None)
        except Exception:  # noqa: BLE001
            return default
    return default if cur is None else cur


def build_channels(config: Any, *, timeout: float = 12.0) -> dict[str, Channel]:
    """按配置构建当前启用的通道实例（按 kind 索引：email / sms / push）。

    只返回配置了 service provider 的通道；是否投递由 channels.enabled 顺序决定。
    """
    channels: dict[str, Channel] = {}

    mail_provider = str(
        _dig(config, "channels", "mail_provider", default="aliyun") or "aliyun"
    ).lower()
    if mail_provider == "smtp":
        channels["email"] = SmtpChannel(
            _dig(config, "channels", "smtp", default={}) or {}, timeout=timeout
        )
    elif mail_provider == "aliyun":
        channels["email"] = MailAliyunChannel(
            _dig(config, "channels", "mail_aliyun", default={}) or {}, timeout=timeout
        )
    elif mail_provider == "tencent":
        channels["email"] = MailTencentChannel(
            _dig(config, "channels", "mail_tencent", default={}) or {}, timeout=timeout
        )

    sms_provider = str(
        _dig(config, "channels", "sms_provider", default="none") or "none"
    ).lower()
    sms_common = _dig(config, "channels", "sms_common", default={}) or {}
    if sms_provider == "aliyun":
        channels["sms"] = SmsAliyunChannel(
            _dig(config, "channels", "sms_aliyun", default={}) or {},
            sms_common,
            timeout=timeout,
        )
    elif sms_provider == "tencent":
        channels["sms"] = SmsTencentChannel(
            _dig(config, "channels", "sms_tencent", default={}) or {},
            sms_common,
            timeout=timeout,
        )
    elif sms_provider == "baidu":
        channels["sms"] = SmsBaiduChannel(
            _dig(config, "channels", "sms_baidu", default={}) or {},
            sms_common,
            timeout=timeout,
        )

    bark_cfg = _dig(config, "channels", "bark", default={}) or {}
    if isinstance(bark_cfg, Mapping) and str(bark_cfg.get("key") or "").strip():
        channels["push"] = BarkChannel(bark_cfg, timeout=min(timeout, 8.0))

    return channels


__all__ = [
    "ERROR_KINDS",
    "BarkChannel",
    "Channel",
    "ChannelError",
    "MailAliyunChannel",
    "MailTencentChannel",
    "Message",
    "SendResult",
    "SmsAliyunChannel",
    "SmsBaiduChannel",
    "SmsChannelBase",
    "SmsTencentChannel",
    "SmtpChannel",
    "build_channels",
    "classify_exception",
    "classify_message",
    "contains_url",
    "lazy_import",
    "render_email_body",
    "render_email_html",
]
