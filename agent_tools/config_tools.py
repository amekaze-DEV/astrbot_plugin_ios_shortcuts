"""Agent 配置工具的纯逻辑实现（供 main.py 中的 @filter.llm_tool 方法调用）。

职责：
    - 配置修改前校验与脱敏回显（二次确认才写入）
    - 绑定状态脱敏摘要
    - 规则骨架生成
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..core.redact import mask_email, mask_phone, redact_text
from ..services.binder import Binding
from ..services.config_manager import ConfigManager

TOOL_NAMES = (
    "ios_shortcuts_get_config",
    "ios_shortcuts_set_config",
    "ios_shortcuts_test_channel",
    "ios_shortcuts_binding_status",
    "ios_shortcuts_rule_scaffold",
)


def _brief(value: Any) -> str:
    if isinstance(value, str) and len(value) > 120:
        return value[:120] + "…"
    return repr(value)


def preview_change(cfg: ConfigManager, path: str, value: str) -> tuple[bool, str]:
    """校验并回显待修改项（不写入）。返回 (是否可修改, 给 LLM 的回显文本)。"""
    path = (path or "").strip()
    try:
        old_masked, new_masked, _converted = cfg.preview_change(path, value)
    except ValueError as exc:
        return False, (
            f"❌ 配置校验失败：{exc}\n"
            "可用路径示例：shortcut.name、shortcut.default_app、channels.mail_provider、"
            "security.auto_trigger、advanced.http_timeout_seconds。"
            "先用 ios_shortcuts_get_config 查询完整路径。"
        )
    msg = (
        f"即将修改配置 {path}：{_brief(old_masked)} → {_brief(new_masked)}（敏感字段已脱敏）。\n"
        "请把以上变化回显给用户确认；确认后再次调用 ios_shortcuts_set_config 并传 confirm=true 才会真正写入，"
        "用户不同意则无需再次调用。"
    )
    return True, msg


async def apply_change(
    cfg: ConfigManager, path: str, value: str
) -> tuple[bool, str, Any]:
    """真正写入并保存配置。返回 (是否成功, 提示文本, 转换后的值)。"""
    path = (path or "").strip()
    try:
        converted = cfg.set(path, value)
    except ValueError as exc:
        return False, f"❌ 配置校验失败：{exc}", None
    try:
        await cfg.save()
    except Exception as exc:  # noqa: BLE001
        return False, f"❌ 配置保存失败：{redact_text(str(exc))[:150]}", None
    return (
        True,
        f"✅ 已更新 {path} = {_brief(cfg.masked_value(path))}（已保存）。",
        converted,
    )


def binding_status_text(identity: str, binding: Binding | None) -> str:
    if binding is None:
        return f"用户 {identity} 尚未绑定任何收件地址。"
    email = (
        mask_email(binding.email)
        if (binding.email and binding.email_verified)
        else "未绑定"
    )
    phone = (
        mask_phone(binding.phone)
        if (binding.phone and binding.phone_verified)
        else "未绑定"
    )
    prefs = json.dumps(binding.preferences or {}, ensure_ascii=False)
    return (
        f"用户 {identity} 的绑定状态：\n"
        f"- 邮箱：{email}\n"
        f"- 手机：{phone}\n"
        f"- 捷径名覆盖：{binding.shortcut_name or '（使用全局 shortcut.name）'}\n"
        f"- 偏好：{prefs}"
    )


def rule_scaffold_text(name: str) -> str:
    """生成新规则代码骨架（基于 rules/__template__.py）。"""
    raw = (name or "").strip() or "my_rule"
    safe = re.sub(r"[^A-Za-z0-9_]", "_", raw).strip("_") or "my_rule"
    if safe[0].isdigit():
        safe = "r_" + safe
    cls_name = "".join(p.capitalize() for p in safe.split("_") if p) + "Rule"
    path = Path(__file__).resolve().parent.parent / "rules" / "__template__.py"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        text = "# 未找到 rules/__template__.py"
    text = text.replace('name = "template_example"', f'name = "{safe}"').replace(
        "class TemplateRule", f"class {cls_name}"
    )
    return (
        f"规则骨架（name={safe}，类名 {cls_name}）：\n"
        f"1) 保存为 rules/{safe}.py 并补全解析逻辑；\n"
        "2) 重启插件或在聊天中发送 /sc rule reload 生效；\n"
        "3) 用 /sc rule list 查看是否加载，/sc parse <链接> 验证。\n\n" + text
    )
