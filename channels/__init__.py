"""channels 包：通道接口、邮件通道实现与工厂函数。"""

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
    dig_config,
    lazy_import,
    register_channel,
    registered_channels,
    render_email_body,
    render_email_html,
)
from .mail_agently import MailAgentlyChannel
from .mail_aliyun import MailAliyunChannel
from .mail_tencent import MailTencentChannel
from .smtp import SmtpChannel

_DISCOVERED = False

# 支持的邮件服务商（与 _conf_schema.json 的 channels.mail_providers 选项保持一致）
MAIL_PROVIDERS = ("aliyun", "tencent", "agently", "smtp")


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


def configured_mail_providers(config: Any) -> list[str]:
    """读取邮件服务商优先级列表（靠前优先尝试，靠后作为备用）。

    新配置项为 channels.mail_providers（有序列表）；缺失时兼容旧的单值
    channels.mail_provider。过滤未知/重复项。
    """
    raw = dig_config(config, "channels", "mail_providers", default=None)
    values: list[Any]
    if raw is None:
        legacy = (
            str(dig_config(config, "channels", "mail_provider", default="") or "")
            .strip()
            .lower()
        )
        values = [legacy] if legacy else []
    elif isinstance(raw, str):
        text = raw.strip()
        if text.startswith("["):
            # 极少数情况下配置以 JSON 字符串形式落盘
            parsed: Any = None
            try:
                import json

                parsed = json.loads(text)
            except Exception:  # noqa: BLE001
                parsed = None
            values = parsed if isinstance(parsed, list) else []
        else:
            values = [p.strip() for p in text.replace("，", ",").split(",")]
    elif isinstance(raw, (list, tuple)):
        values = list(raw)
    else:
        values = []

    out: list[str] = []
    for item in values:
        provider = str(item or "").strip().lower()
        if provider in MAIL_PROVIDERS and provider not in out:
            out.append(provider)
    return out


def build_channels(config: Any, *, timeout: float = 12.0) -> dict[str, Channel]:
    """按配置构建当前启用的通道实例。

    邮件通道按 ``channels.mail_providers`` 的顺序逐个构建，实例键为 ``email:<provider>``，
    顺序即优先级（DeliveryService 会先试靠前的键，失败/熔断时自动降级到下一个）；
    其它 kind 仍按 ``channels.<kind>_provider`` 自动选择并以其 kind 作为键。
    新增通道：继承 Channel 并用 ``@register_channel(kind, provider)`` 登记构造器即可。
    """
    _discover_channel_modules()
    channels: dict[str, Channel] = {}
    builders = registered_channels()

    # 1) 邮件：可同时启用多个服务商，顺序即优先级
    for provider in configured_mail_providers(config):
        builder = builders.get(("email", provider))
        if builder is None:
            continue
        channel = builder(config, timeout=timeout)
        if channel is not None:
            channels[f"email:{provider}"] = channel

    # 2) 其它 kind（扩展通道）：按 channels.<kind>_provider 单选
    for (kind, provider), builder in builders.items():
        if kind == "email":
            continue
        field = f"{kind}_provider"
        chosen = str(dig_config(config, "channels", field, default="none") or "none")
        if chosen.lower() != provider:
            continue
        channel = builder(config, timeout=timeout)
        if channel is not None:
            channels[kind] = channel
    return channels


__all__ = [
    "ERROR_KINDS",
    "MAIL_PROVIDERS",
    "Channel",
    "ChannelError",
    "MailAgentlyChannel",
    "MailAliyunChannel",
    "MailTencentChannel",
    "Message",
    "SendResult",
    "SmtpChannel",
    "build_channels",
    "classify_exception",
    "classify_message",
    "configured_mail_providers",
    "dig_config",
    "lazy_import",
    "register_channel",
    "registered_channels",
    "render_email_body",
    "render_email_html",
]
