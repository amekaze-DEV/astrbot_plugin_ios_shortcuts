"""通道抽象接口、消息/结果模型与统一错误分类。"""

from __future__ import annotations

import html as html_lib
import importlib
import json
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..core.intent import Intent
from ..core.redact import redact_text

# 统一错误类型：配置错误 / 认证失败 / 额度欠费 / 模板审核 / 网络超时 / 未知
ERROR_KINDS = (
    "config",
    "auth",
    "quota",
    "template",
    "network",
    "rate_limit",
    "unknown",
)


@dataclass
class Message:
    """待投递消息（邮件）。"""

    subject: str
    text: str
    html: str | None = None
    url: str | None = None
    intent: Intent | None = None
    # 幂等键：同时用作厂商侧 OutId/SessionContext，重试时保持不变
    dedup_key: str | None = None
    labels: dict[str, Any] = field(default_factory=dict)
    # 主链接按钮文案（如「在高德地图中打开」）；为空时使用默认文案
    url_label: str | None = None
    # 备选链接 [(名称, url)]，例如其他两家地图 App 的 iOS Deep Link
    alt_links: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class SendResult:
    ok: bool
    provider_msg_id: str | None = None
    error: str | None = None
    latency_ms: int = 0
    retryable: bool = False
    error_kind: str | None = None
    code: str | None = None


class ChannelError(Exception):
    """通道内部异常（缺失依赖、配置错误等）。"""

    def __init__(
        self, message: str, *, kind: str = "config", retryable: bool = False
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.retryable = retryable


class Channel(ABC):
    """通道抽象基类。"""

    name: str = "base"
    provider: str = "base"
    kind: str = "email"  # email
    supports_url: bool = True

    @abstractmethod
    async def send(self, to: str, content: Message) -> SendResult:
        """发送消息。实现方不得抛出未捕获的业务异常（或抛出后由 delivery 统一分类）。"""

    async def health_check(self) -> tuple[bool, str]:
        """配置/连通性自检（不应产生计费或副作用）。"""
        return True, "配置检查通过"

    async def close(self) -> None:
        """释放资源。"""
        return


def lazy_import(module_name: str, pip_name: str | None = None) -> Any:
    """延迟导入厂商 SDK；缺失时给出明确安装提示（不导致插件加载失败）。"""
    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        pkg = pip_name or module_name.split(".")[0]
        raise ChannelError(
            f"缺少可选依赖 {pkg}，请执行: pip install {pkg}（或在配置中改用其他通道）",
            kind="config",
            retryable=False,
        ) from exc
    except Exception as exc:  # SDK 内部初始化异常
        raise ChannelError(
            f"加载可选依赖 {module_name} 失败: {redact_text(str(exc))[:120]}",
            kind="config",
            retryable=False,
        ) from exc


def render_email_html(content: Message) -> str:
    """邮件 HTML 正文：主 Deep Link 按钮 + 纯文本备选链接 + 其他地图 App 备选。"""
    subject = html_lib.escape(content.subject or "")
    body = html_lib.escape(content.text or "").replace("\n", "<br>")
    parts = [
        "<div style=\"font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif;font-size:15px;line-height:1.6;color:#222\">",
        f'<h3 style="margin:0 0 12px">{subject}</h3>',
        f'<p style="margin:0 0 16px">{body}</p>',
    ]
    if content.url:
        href = html_lib.escape(content.url, quote=True)
        label = html_lib.escape(content.url_label or "点击打开地图")
        parts.append(
            f'<p style="margin:0 0 12px"><a href="{href}" '
            'style="display:inline-block;padding:10px 18px;background:#0a84ff;color:#fff;'
            f'border-radius:8px;text-decoration:none;font-weight:600">{label}</a></p>'
        )
        parts.append(
            f'<p style="margin:0;color:#888;font-size:12px;word-break:break-all">若按钮无法点击，请复制下方链接到 Safari 打开：<br>{html_lib.escape(content.url)}</p>'
        )
    if content.alt_links:
        parts.append(
            '<p style="margin:16px 0 4px;color:#555;font-size:13px">其他地图 App：</p>'
        )
        for name, url in content.alt_links:
            href = html_lib.escape(url, quote=True)
            parts.append(
                f'<p style="margin:4px 0;font-size:13px;word-break:break-all">{html_lib.escape(name)}：'
                f'<a href="{href}" style="color:#0a84ff">{html_lib.escape(url)}</a></p>'
            )
    parts.append("</div>")
    return "".join(parts)


def render_email_body(content: Message) -> str:
    """邮件纯文本正文。"""
    lines = [content.subject or "", "", content.text or ""]
    if content.url:
        lines.extend(
            [
                "",
                f"{content.url_label or '点击打开地图'}（在 iPhone 上点击，或复制到 Safari 打开）：",
                content.url,
            ]
        )
    if content.alt_links:
        lines.extend(["", "其他地图 App："])
        for name, url in content.alt_links:
            lines.append(f"{name}：{url}")
    return "\n".join(lines).strip() + "\n"


_QUOTA_BALANCE_HINTS = (
    "balance",
    "amount_not_enough",
    "out_of_service",
    "欠费",
    "余额",
    "insufficient",
    "out of service",
)
_QUOTA_RATE_HINTS = ("throttl", "limit", "frequency", "too many", "qps", "频繁", "rate")
_AUTH_HINTS = (
    "invalidaccesskeyid",
    "signaturedoesnotmatch",
    "authfailure",
    "unauthorized",
    "authentication",
    "invalid credential",
    "accesskey",
    "secretid",
    "smtpauth",
    "535 ",
    "invalid login",
)
_TEMPLATE_HINTS = (
    "template",
    "模板",
    "signature",
    "签名",
    "urlforbidden",
    "not approved",
    "未审核",
    "审核",
    "smtpdataerror",
    "554 ",
)
_NETWORK_HINTS = (
    "timeout",
    "timed out",
    "connect",
    "connection",
    "network",
    "dns",
    "ssl",
    "eof",
    "reset",
    "unreachable",
    "temporarily",
    "socket",
)


def classify_message(code: str | None, message: str | None) -> tuple[str, bool, str]:
    """根据错误码/错误文本分类，返回 (kind, retryable, 用户可执行提示)。"""
    text = f"{code or ''} {message or ''}".lower()
    if any(h in text for h in _QUOTA_BALANCE_HINTS):
        return "quota", False, "账户额度不足或欠费，请到服务商控制台充值/检查套餐"
    if any(h in text for h in _QUOTA_RATE_HINTS):
        return "quota", True, "触发服务商限频，请稍后重试并降低发送频率"
    if any(h in text for h in _AUTH_HINTS):
        return (
            "auth",
            False,
            "认证失败，请检查 AK/SK、密码/授权码或发信地址是否开启权限",
        )
    if any(h in text for h in _TEMPLATE_HINTS):
        return (
            "template",
            False,
            "模板/签名未通过或内容不合规，请检查控制台模板审核状态",
        )
    if any(h in text for h in _NETWORK_HINTS):
        return "network", True, "网络异常或超时，请检查服务器网络后重试"
    return "unknown", False, "发送失败，请查看日志或运行 /sc doctor 排查"


def classify_exception(exc: BaseException) -> tuple[str, bool, str]:
    """把异常转换为 (kind, retryable, 脱敏后的用户提示)。"""
    code = ""
    for attr in ("code", "Code", "errno", "error_code"):
        val = getattr(exc, attr, None)
        if val:
            code = str(val)
            break
    msg = redact_text(str(exc))[:200]
    kind, retryable, hint = classify_message(code, msg)
    detail = f"{code}: {msg}" if code else msg
    return kind, retryable, f"{hint}（{detail}）"


def elapsed_ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def dumps_json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


# ---------- 通道构造器注册表（P6：新增通道只需继承 Channel 并登记构造器） ----------

ChannelBuilder = Callable[..., Channel]
_CHANNEL_BUILDERS: dict[tuple[str, str], ChannelBuilder] = {}


def dig_config(data: Any, *keys: str, default: Any = None) -> Any:
    """从嵌套配置（dict / AstrBotConfig）按路径安全取值。"""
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


def register_channel(kind: str, provider: str):
    """装饰器：登记某 kind 下 provider 的通道构造器。

    构造器签名约定：``factory(config, *, timeout: float) -> Channel | None``
    （返回 None 表示当前配置未启用该通道）。
    """

    def decorator(builder: ChannelBuilder) -> ChannelBuilder:
        _CHANNEL_BUILDERS[(kind.lower(), provider.lower())] = builder
        return builder

    return decorator


def registered_channels() -> dict[tuple[str, str], ChannelBuilder]:
    """返回已登记的 (kind, provider) → 构造器 映射。"""
    return dict(_CHANNEL_BUILDERS)
