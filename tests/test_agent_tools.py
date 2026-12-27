"""Agent 配置助手测试（P7）：LLM 工具、二次确认、脱敏、5 个自然语言示例的端到端工具流。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from astrbot_plugin_ios_shortcuts.main import IosShortcutsPlugin

from tests.conftest import FakeChannel, FakeEvent, make_config

ADMIN = FakeEvent("", sender_id="admin-1")
ALICE = "testplat:alice"


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    monkeypatch.setenv("IOS_SHORTCUTS_DATA_DIR", str(tmp_path / "data"))
    p = IosShortcutsPlugin(SimpleNamespace(), make_config())
    return p


async def _init(p):
    await p.initialize()
    await p.binder.bind_verified(ALICE, "email", "alice@example.com")


def swap_email_channel(p):
    fake = FakeChannel()
    for key in list(p.channels):
        p.channels[key] = fake
    p.delivery._channels = p.channels
    p.delivery._order = list(p.channels)
    return fake


# ---------------- 查询 / 修改配置 ----------------


@pytest.mark.asyncio
async def test_get_config_tool_admin_and_masking(plugin):
    await _init(plugin)
    try:
        denied = await plugin.ios_shortcuts_get_config(
            FakeEvent("", sender_id="alice"), "navigation.name"
        )
        assert "仅管理员" in denied

        one = await plugin.ios_shortcuts_get_config(ADMIN, "mail.smtp.password")
        assert '"***"' in one and "smtp-secret-value" not in one

        one_plain = await plugin.ios_shortcuts_get_config(ADMIN, "navigation.name")
        assert "地图直达" in one_plain

        everything = await plugin.ios_shortcuts_get_config(ADMIN, "")
        assert "smtp-secret-value" not in everything
        assert len(everything) <= 3600

        unknown = await plugin.ios_shortcuts_get_config(ADMIN, "foo.bar")
        assert "未知配置项" in unknown
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_set_config_requires_two_step_confirmation(plugin):
    await _init(plugin)
    try:
        denied = await plugin.ios_shortcuts_set_config(
            FakeEvent("", sender_id="alice"), "navigation.name", "x", True
        )
        assert "仅管理员" in denied

        # 第一次调用：仅校验回显，不写入
        preview = await plugin.ios_shortcuts_set_config(
            ADMIN, "navigation.name", "回家导航", False
        )
        assert "即将修改配置 navigation.name" in preview
        assert "地图直达" in preview and "回家导航" in preview
        assert "confirm=true" in preview
        assert plugin.cfg.get("navigation.name") == "地图直达"

        # 密钥字段回显脱敏
        secret_preview = await plugin.ios_shortcuts_set_config(
            ADMIN, "mail.smtp.password", "brand-new-secret", False
        )
        assert "brand-new-secret" not in secret_preview
        assert "***" in secret_preview

        # 确认写入
        applied = await plugin.ios_shortcuts_set_config(
            ADMIN, "navigation.name", "回家导航", True
        )
        assert "已更新 navigation.name" in applied
        assert "配置校验通过" in applied
        assert plugin.cfg.get("navigation.name") == "回家导航"

        # 非法路径 / 非法值
        bad_path = await plugin.ios_shortcuts_set_config(ADMIN, "foo.bar", "x", False)
        assert "❌" in bad_path and "未知配置项" in bad_path
        bad_value = await plugin.ios_shortcuts_set_config(
            ADMIN, "mail.providers", "gmail", False
        )
        assert "❌" in bad_value and "可选" in bad_value
        bad_confirm = await plugin.ios_shortcuts_set_config(
            ADMIN, "mail.providers", "gmail", True
        )
        assert "❌" in bad_confirm and plugin.cfg.get_list("mail.providers", []) == [
            "agently"
        ]
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_test_channel_tool(plugin):
    await _init(plugin)
    try:
        denied = await plugin.ios_shortcuts_test_channel(
            FakeEvent("", sender_id="alice")
        )
        assert "仅管理员" in denied

        # 未构建邮件通道时给出明确提示
        saved = plugin.channels.pop("email:agently")
        try:
            not_enabled = await plugin.ios_shortcuts_test_channel(ADMIN)
            assert "未启用" in not_enabled
        finally:
            plugin.channels["email:agently"] = saved

        # 管理员绑定邮箱并替换通道后发送测试
        await plugin.binder.bind_verified(
            "testplat:admin-1", "email", "admin@example.com"
        )
        fake = swap_email_channel(plugin)
        ok = await plugin.ios_shortcuts_test_channel(ADMIN)
        assert "✅" in ok and "a***@example.com" in ok
        assert len(fake.calls) == 1 and fake.calls[0][0] == "admin@example.com"
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_binding_status_tool(plugin):
    await _init(plugin)
    try:
        own = await plugin.ios_shortcuts_binding_status(
            FakeEvent("", sender_id="alice")
        )
        assert "a***@example.com" in own
        assert "alice@example.com" not in own
        assert "手机" not in own  # 短信链路已移除，绑定状态仅显示邮箱

        # 非管理员查询他人 → 拒绝
        denied = await plugin.ios_shortcuts_binding_status(
            FakeEvent("", sender_id="alice"), "testplat:someone"
        )
        assert "仅管理员" in denied

        # 管理员查询他人
        other = await plugin.ios_shortcuts_binding_status(ADMIN, ALICE)
        assert "a***@example.com" in other and "alice@example.com" not in other

        nobody = await plugin.ios_shortcuts_binding_status(ADMIN, "testplat:nobody")
        assert "尚未绑定" in nobody
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_rule_scaffold_tool(plugin):
    await _init(plugin)
    try:
        denied = await plugin.ios_shortcuts_rule_scaffold(
            FakeEvent("", sender_id="alice"), "mymap"
        )
        assert "仅管理员" in denied

        scaffold = await plugin.ios_shortcuts_rule_scaffold(ADMIN, "my map!")
        assert "@register_rule" in scaffold
        assert 'name = "my_map"' in scaffold
        assert "class MyMapRule" in scaffold
        assert "rules/my_map.py" in scaffold
        # 模板包含对应测试模板（P6）
        assert "TEST_TEMPLATE" in scaffold and "@pytest.mark.asyncio" in scaffold
    finally:
        await plugin.terminate()


# ---------------- P7：5 个自然语言示例（模拟 Agent 调用工具的两步流程） ----------------


@pytest.mark.asyncio
async def test_natural_language_examples_via_tools(plugin):
    await _init(plugin)
    try:
        # 示例 1：“帮我把邮件服务商换成通用 SMTP，凭证我稍后填”
        step1 = await plugin.ios_shortcuts_set_config(
            ADMIN, "mail.providers", "smtp", False
        )
        assert "即将修改配置 mail.providers" in step1
        assert "smtp" in step1
        applied = await plugin.ios_shortcuts_set_config(
            ADMIN, "mail.providers", "smtp", True
        )
        assert "已更新 mail.providers" in applied
        assert "仍有错误" in applied and "mail.smtp" in applied  # 提示补充 SMTP 凭证
        assert plugin.cfg.get_list("mail.providers", []) == ["smtp"]
        assert plugin.channels["email:smtp"].provider == "smtp"
        # 依次补齐凭证字段后校验通过
        for path, value in (
            ("mail.smtp.host", "smtp.example.com"),
            ("mail.smtp.port", "587"),
            ("mail.smtp.security", "starttls"),
            ("mail.smtp.from_addr", "noreply@example.com"),
            ("mail.smtp.from_name", "CarPlay助手"),
        ):
            res = await plugin.ios_shortcuts_set_config(ADMIN, path, value, True)
            assert "已更新" in res
        final_get = await plugin.ios_shortcuts_get_config(ADMIN, "mail.providers")
        assert "smtp" in final_get
        assert plugin.cfg.get("mail.smtp.host") == "smtp.example.com"
        assert [i for i in plugin.issues if i.level == "error"] == []

        # 示例 2：“把标签名改成 回家导航”
        preview2 = await plugin.ios_shortcuts_set_config(
            ADMIN, "navigation.name", "回家导航", False
        )
        assert "回家导航" in preview2
        res2 = await plugin.ios_shortcuts_set_config(
            ADMIN, "navigation.name", "回家导航", True
        )
        assert (
            "配置校验通过" in res2 and plugin.cfg.get("navigation.name") == "回家导航"
        )

        # 示例 3：“把自动触发关掉”
        res3 = await plugin.ios_shortcuts_set_config(
            ADMIN, "navigation.auto_trigger", "false", True
        )
        assert (
            "配置校验通过" in res3
            and plugin.cfg.get("navigation.auto_trigger") is False
        )

        # 示例 4：“每日发送上限调到 50、单用户冷却改成 5 秒”
        res4 = await plugin.ios_shortcuts_set_config(
            ADMIN, "security.daily_limit", "50", True
        )
        res4b = await plugin.ios_shortcuts_set_config(
            ADMIN, "security.cooldown_seconds", "5", True
        )
        assert "配置校验通过" in res4 and "配置校验通过" in res4b
        assert plugin.cfg.get("security.daily_limit") == 50
        assert plugin.cfg.get("security.cooldown_seconds") == 5

        # 示例 5：“查一下 alice 绑定状态”
        res5 = await plugin.ios_shortcuts_binding_status(ADMIN, ALICE)
        assert "a***@example.com" in res5 and "alice@example.com" not in res5
    finally:
        await plugin.terminate()
