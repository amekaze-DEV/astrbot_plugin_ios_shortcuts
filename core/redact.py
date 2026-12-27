"""日志脱敏工具：手机号、邮箱、密钥一律脱敏后再写入日志/回执。

硬约束 4：日志中手机号、邮箱、密钥一律脱敏，密钥不得写入日志。
所有模块对外输出敏感信息时统一走本模块。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_PHONE_FIND_RE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
_EMAIL_FIND_RE = re.compile(
    r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*(@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)"
)

# 字段名包含以下片段时视为密钥，展示时一律替换为 ***
_SECRET_KEY_HINTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "access_key",
    "apikey",
    "api_key",
    "private_key",
    "authorization",
    "credential",
)
# 字段名包含以下片段时视为联系方式
_PHONE_KEY_HINTS = ("phone", "mobile", "tel")
_EMAIL_KEY_HINTS = ("email", "mail_addr", "to_address")


def mask_phone(phone: str | None) -> str:
    """手机号脱敏：138****1111；过短号码全部打码。"""
    if not phone:
        return ""
    s = str(phone).strip()
    digits = s.lstrip("+").replace(" ", "").replace("-", "")
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    if len(digits) >= 7:
        return f"{digits[:3]}****{digits[-4:]}"
    return "*" * len(s)


def mask_email(email: str | None) -> str:
    """邮箱脱敏：m***@qq.com。"""
    if not email:
        return ""
    s = str(email).strip()
    if "@" not in s:
        return mask_secret(s)
    local, domain = s.split("@", 1)
    if len(local) <= 1:
        return f"*@{domain}"
    return f"{local[0]}***@{domain}"


def mask_secret(value: Any) -> str:
    """密钥统一替换为 ***（空值返回空字符串）。"""
    if value is None or value == "":
        return ""
    return "***"


def mask_target(channel: str | None, value: str | None) -> str:
    """按通道类型对收件目标脱敏（用于回执与日志）。"""
    if not value:
        return ""
    ch = (channel or "").lower()
    if ch in ("sms", "phone", "mobile"):
        return mask_phone(value)
    if ch in ("email", "mail", "smtp"):
        return mask_email(value)
    return redact_text(str(value))


def redact_text(text: str | None) -> str:
    """对任意文本中的手机号与邮箱做脱敏。"""
    if not text:
        return ""
    s = str(text)
    s = _EMAIL_FIND_RE.sub(lambda m: f"{m.group(1)}***{m.group(2)}", s)
    s = _PHONE_FIND_RE.sub(lambda m: f"{m.group(1)}****{m.group(2)}", s)
    return s


def is_secret_key(key: str) -> bool:
    """判断字段名是否属于密钥类字段。"""
    k = str(key or "").lower()
    return any(h in k for h in _SECRET_KEY_HINTS)


# 兼容旧名字
_is_secret_key = is_secret_key


def safe_mapping(data: Any, *, depth: int = 0) -> Any:
    """递归复制 mapping/list，按字段名对密钥/手机号/邮箱脱敏。"""
    if depth > 8:
        return "***"
    if isinstance(data, Mapping):
        out: dict[str, Any] = {}
        for key, value in data.items():
            k = str(key)
            kl = k.lower()
            if _is_secret_key(k) and not isinstance(
                value, (dict, Mapping, list, tuple)
            ):
                out[k] = mask_secret(value)
            elif any(h in kl for h in _PHONE_KEY_HINTS) and isinstance(value, str):
                out[k] = mask_phone(value)
            elif any(h in kl for h in _EMAIL_KEY_HINTS) and isinstance(value, str):
                out[k] = mask_email(value)
            else:
                out[k] = safe_mapping(value, depth=depth + 1)
        return out
    if isinstance(data, (list, tuple)):
        return [safe_mapping(v, depth=depth + 1) for v in data]
    if isinstance(data, str):
        return redact_text(data)
    return data


def safe_value(value: Any) -> str:
    """把任意值转为可安全写入日志的短字符串。"""
    s = redact_text(str(value))
    return s[:300]
