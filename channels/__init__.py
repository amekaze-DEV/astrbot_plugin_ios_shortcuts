"""channels 包：通道接口、邮件/短信/推送通道实现与工厂函数。"""

from __future__ import annotations

import importlib
import pkgutil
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
    dig_config,
    lazy_import,
    register_channel,
    registered_channels,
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

_DISCOVERED = False

# kind → 配置里选择服务商的字段名 / 默认值
_PROVIDER_FIELD = {
    "email": "mail_provider",
    "sms": "sms_provider",
    "push": "push_provider",
}
_PROVIDER_DEFAULT = {"email": "aliyun", "sms": "none", "push": "bark"}


def _discover_channel_modules() -> None:
    """自动导入 channels/ 下所有通道模块，使 @register_channel 生效（新增通道无需修改本文件）。"""
    global _DISCOVERED
    if _DISCOVERED:
        return
    pkg = importlib.import_module(__name__)
    for mod in pkgutil.iter_modules(pkg.__path__):
        if mod.name in ("base", "__init__") or mod.name.startswith("_"):
            continue
        importlib.import_module(f"{__name__}.{mod.name}")
    _DISCOVERED = True


def build_channels(config: Any, *, timeout: float = 12.0) -> dict[str, Channel]:
    """按配置构建当前启用的通道实例（按 kind 索引：email / sms / push）。

    新增通道：继承 Channel 并用 ``@register_channel(kind, provider)`` 登记构造器即可，
    本函数依据 channels.mail_provider / channels.sms_provider / channels.push_provider 自动选择；
    构造器返回 None 表示该配置下未启用（如 Bark key 为空）。
    """
    _discover_channel_modules()
    channels: dict[str, Channel] = {}
    for (kind, provider), builder in registered_channels().items():
        field = _PROVIDER_FIELD.get(kind, f"{kind}_provider")
        default = _PROVIDER_DEFAULT.get(kind, "none")
        chosen = str(
            dig_config(config, "channels", field, default=default) or default
        ).lower()
        if chosen != provider:
            continue
        channel = builder(config, timeout=timeout)
        if channel is not None:
            channels[kind] = channel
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
    "dig_config",
    "lazy_import",
    "register_channel",
    "registered_channels",
    "render_email_body",
    "render_email_html",
]
