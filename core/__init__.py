"""core 纯逻辑层：统一意图、坐标系转换、快捷指令 URL 契约、脱敏工具。

本包不进行任何网络 I/O，也不依赖 AstrBot 运行时，便于单元测试。
"""

from .coords import convert, out_of_china
from .intent import APPS, INTENT_TYPES, MODES, SYS_VALUES, Coord, Intent
from .redact import (
    mask_email,
    mask_phone,
    mask_secret,
    mask_target,
    redact_text,
    safe_mapping,
)
from .shortcut_url import (
    build_shortcut_url,
    encode_text,
    parse_payload,
    parse_shortcut_url,
)

__all__ = [
    "APPS",
    "INTENT_TYPES",
    "MODES",
    "SYS_VALUES",
    "Coord",
    "Intent",
    "build_shortcut_url",
    "convert",
    "encode_text",
    "mask_email",
    "mask_phone",
    "mask_secret",
    "mask_target",
    "out_of_china",
    "parse_payload",
    "parse_shortcut_url",
    "redact_text",
    "safe_mapping",
]
