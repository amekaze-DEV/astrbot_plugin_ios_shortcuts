"""快捷指令 URL 契约实现（P0）。

契约：
    shortcuts://run-shortcut?name=<捷径名>&input=text&text=<urlencode(JSON)>

要点（已按 Apple 官方文档核对）：
    - 文本输入必须 `input=text` + `text=<URL 编码后的文本>`；
    - 空格编码为 %20（使用 quote 而非 urlencode/quote_plus，避免出现 +）；
    - JSON 使用短键且紧凑输出，`ensure_ascii=True` 保证纯 ASCII，避免邮件链路转码破坏。
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

from .intent import PAYLOAD_VERSION, Intent

SHORTCUT_PREFIX = "shortcuts://run-shortcut"
MAX_SHORTCUT_NAME_LEN = 64


def encode_text(text: str) -> str:
    """对 text 参数做严格百分号编码（不保留任何安全字符，空格 → %20）。"""
    return quote(text, safe="")


def build_shortcut_url(
    intent: Intent,
    shortcut_name: str,
    *,
    include_raw: bool = True,
    max_raw: int = 256,
) -> str:
    """根据 Intent 与捷径名生成 shortcuts:// 执行 URL。"""
    name = (shortcut_name or "").strip()
    if not name:
        raise ValueError("捷径名称不能为空")
    if len(name) > MAX_SHORTCUT_NAME_LEN:
        raise ValueError(f"捷径名称过长（最多 {MAX_SHORTCUT_NAME_LEN} 个字符）")
    errors = intent.validate()
    if errors:
        raise ValueError("Intent 校验失败: " + "; ".join(errors))
    payload = intent.to_payload(include_raw=include_raw, max_raw=max_raw)
    text = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    return (
        f"{SHORTCUT_PREFIX}?name={quote(name, safe='')}"
        f"&input=text&text={encode_text(text)}"
    )


def parse_payload(text: str) -> dict[str, Any]:
    """解析 text 参数里的 JSON（供调试/往返测试）。"""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("payload 必须为 JSON 对象")  # noqa: TRY004
    version = data.get("v")
    if version is not None and version != PAYLOAD_VERSION:
        raise ValueError(f"不支持的 payload 版本: {version!r}")
    return data


def parse_shortcut_url(url: str) -> dict[str, Any]:
    """解析 shortcuts://run-shortcut URL，返回 {name, payload, intent}。

    校验失败抛出 ValueError。
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL 为空")
    parts = urlsplit(url.strip())
    if parts.scheme != "shortcuts":
        raise ValueError(f"scheme 必须为 shortcuts，实际: {parts.scheme!r}")
    target = parts.netloc or parts.path.lstrip("/")
    if target != "run-shortcut":
        raise ValueError(f"不支持的快捷指令动作: {target!r}")
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    if "name" not in query:
        raise ValueError("缺少 name 参数")
    if query.get("input") != "text":
        raise ValueError("input 参数必须为 text")
    if "text" not in query:
        raise ValueError("缺少 text 参数")
    payload = parse_payload(query["text"])
    return {
        "name": query["name"],
        "payload": payload,
        "intent": Intent.from_payload(payload),
    }
