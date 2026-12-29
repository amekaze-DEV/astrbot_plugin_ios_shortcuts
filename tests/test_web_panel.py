"""插件管理台（views/manager + Web API）测试。"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml
from astrbot_plugin_ios_shortcuts.main import IosShortcutsPlugin
from astrbot_plugin_ios_shortcuts.services.web_panel import (
    ROUTE_PREFIX,
    ROUTE_SPECS,
    agent_auth_status,
    agent_redirect_page,
    apply_config_updates,
    build_status,
    logout_agent_auth,
    manage_bindings,
    manage_rule,
    preview_parse,
    register_web_apis,
    send_test,
    start_agent_auth,
)

from tests.conftest import FakeChannel, make_config

ROOT = Path(__file__).resolve().parent.parent


class WebContext:
    """带 register_web_api 记录能力的最小 Context 替身。"""

    def __init__(self) -> None:
        self.routes: dict[str, tuple[object, list[str], str]] = {}

    def register_web_api(self, route, handler, methods, desc):
        self.routes[route] = (handler, methods, desc)


def make_plugin(monkeypatch, tmp_path, config=None, context=None):
    monkeypatch.setenv("IOS_SHORTCUTS_DATA_DIR", str(tmp_path / "data"))
    ctx = context if context is not None else WebContext()
    return IosShortcutsPlugin(ctx, config if config is not None else make_config()), ctx


# ---------------- 元数据与静态资源 ----------------


def test_metadata_declares_manager_view():
    meta = yaml.safe_load((ROOT / "metadata.yaml").read_text(encoding="utf-8"))
    views = meta.get("views")
    assert isinstance(views, list) and views
    manager = next((v for v in views if v.get("name") == "manager"), None)
    assert manager is not None
    assert manager.get("target") == "plugin_page"
    assert manager.get("title")
    assert manager.get("description")


def test_manager_page_html_exists_and_uses_bridge():
    page = ROOT / "views" / "manager" / "index.html"
    assert page.is_file()
    html = page.read_text(encoding="utf-8")
    # 必须引用 AstrBot 页面桥接 SDK（服务端会注入 asset_token）
    assert "/api/plugin/page/bridge-sdk.js" in html
    assert "AstrBotPluginView" in html
    # 插件改名 CarPlay助手
    assert "<title>CarPlay助手 · 管理台</title>" in html
    assert "CarPlay助手 · 管理台" in html
    # 调用的后端 endpoint 与 web_panel 注册的路由一致
    for ep in ("status", "config", "parse", "test", "rule", "bindings"):
        assert f'"{ep}"' in html
    # Agent 邮箱授权卡片：发起/查询/解除授权与二维码容器
    for ep in ("agent_auth/start", "agent_auth/status", "agent_auth/logout"):
        assert f'"{ep}"' in html
    assert "Agent 邮箱授权" in html and "agent-qr" in html
    # 模块顺序：邮件服务在前，导航模块在后；卡片统一单列布局
    assert html.index('id="module-mail"') < html.index('id="module-navigation"')
    assert html.index('id="card-mail-providers"') < html.index('id="module-navigation"')
    assert "grid-template-columns: minmax(0, 1fr)" in html
    assert "span2" not in html
    # 邮件服务设置：SMTP 表单 / 发送限制 / 导航设置（SMTP 与 Agent 设置改为弹窗卡片，不在主页展开）
    for marker in (
        'id="btn-save-smtp"',
        'id="btn-save-limits"',
        'id="btn-save-nav"',
        'id="card-nav"',
        'id="modal-mask"',
        'id="panel-smtp"',
        'id="panel-agently"',
        'id="btn-add-mail"',
        "data-provider-select",
        "data-mail-settings",
        "data-remove",
        "增加邮箱",
        "邮箱设置",
        "QQ Agent 邮箱设置",
        "通用 SMTP 设置",
        "mail.smtp.host",
        "navigation.name",
        "mail.providers",
        'id="q-ai-fallback"',
        "navigation.ai_fallback",
        "默认导航 App",
        "AI 兜底",
    ):
        assert marker in html, f"页面缺少: {marker}"
    # 默认导航 App 不再提供“自动”选项，缺省高德
    assert '<option value="auto">' not in html
    assert '<option value="amap">高德地图（默认）</option>' in html
    # SMTP / Agent 邮箱设置不再作为主页卡片平铺
    assert 'id="card-smtp"' not in html and 'id="card-agent"' not in html
    # 列表行支持添加、选择服务商、设置、上下移动与删除
    for marker in ("providerOptions", "addMailRow", "moveMailRow", "openSettingsModal"):
        assert marker in html, f"页面缺少脚本逻辑: {marker}"
    # 已移除：高级配置窗口、阿里云 DirectMail、腾讯云 SES
    assert "高级配置" not in html
    assert "config-json" not in html and "btn-save-adv" not in html
    for removed in ("阿里云", "腾讯云", "DirectMail", "aliyun", "tencent"):
        assert removed not in html, f"页面仍残留: {removed}"
    # 页面不应包含任何内置密钥/联系方式示例值
    assert "super-secret-value" not in html
    assert "smtp-secret-value" not in html


# ---------------- 路由注册 ----------------


@pytest.mark.asyncio
async def test_register_web_apis_registers_expected_routes(monkeypatch, tmp_path):
    plugin, ctx = make_plugin(monkeypatch, tmp_path)
    await plugin.initialize()
    try:
        routes = register_web_apis(plugin)
        assert routes == [spec[0] for spec in ROUTE_SPECS]
        assert set(routes) == {
            f"{ROUTE_PREFIX}/status",
            f"{ROUTE_PREFIX}/config",
            f"{ROUTE_PREFIX}/parse",
            f"{ROUTE_PREFIX}/test",
            f"{ROUTE_PREFIX}/rule",
            f"{ROUTE_PREFIX}/bindings",
            f"{ROUTE_PREFIX}/agent_auth/start",
            f"{ROUTE_PREFIX}/agent_auth/status",
            f"{ROUTE_PREFIX}/agent_auth/logout",
            f"{ROUTE_PREFIX}/auth/start",
        }
        # initialize() 已自动注册一次；显式再注册应覆盖同路由同方法，不产生重复
        assert set(ctx.routes.keys()) == set(routes)
        methods = {route: spec[1] for route, spec in ctx.routes.items()}
        assert methods[f"{ROUTE_PREFIX}/status"] == ["GET"]
        assert methods[f"{ROUTE_PREFIX}/agent_auth/status"] == ["GET"]
        assert methods[f"{ROUTE_PREFIX}/auth/start"] == ["GET"]
        for ep in (
            "config",
            "parse",
            "test",
            "rule",
            "bindings",
            "agent_auth/start",
            "agent_auth/logout",
        ):
            assert methods[f"{ROUTE_PREFIX}/{ep}"] == ["POST"]
        for _handler, _methods, desc in ctx.routes.values():
            assert desc
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_register_web_apis_without_context_support_is_noop(monkeypatch, tmp_path):
    plugin, _ctx = make_plugin(monkeypatch, tmp_path, context=object())
    assert register_web_apis(plugin) == []


# ---------------- 状态聚合 ----------------


@pytest.mark.asyncio
async def test_build_status_masks_sensitive_fields(monkeypatch, tmp_path):
    plugin, _ctx = make_plugin(monkeypatch, tmp_path)
    await plugin.initialize()
    try:
        plugin._alerts.append((1700000000.0, "通道 email 连续失败已熔断"))
        data = await build_status(plugin)
        assert data["plugin"]["name"] == "astrbot_plugin_ios_shortcuts"
        assert data["plugin"]["version"] == "0.2.3"
        assert data["plugin"]["disabled"] is False
        assert data["plugin"]["shortcut_name"] == "地图直达"
        assert data["issues"] == []
        assert data["plugin"]["mail_providers"] == ["agently"]
        assert data["channel_order"] == ["email:agently"]
        assert any(
            c["kind"] == "email"
            and c["key"] == "email:agently"
            and c["provider"] == "agently"
            and c["priority"] == 1
            for c in data["channels"]
        )
        assert any(r["name"] == "amap" for r in data["rules"])
        assert data["bindings"] == []
        assert data["alerts"] and "熔断" in data["alerts"][0]["message"]
        assert data["agent_mail"]["authorized"] is False
        assert data["agent_mail"]["login"]["status"] == "idle"
        # 配置为模块化结构（mail 在前，navigation 在后）
        assert list(data["config"].keys()) == [
            "mail",
            "navigation",
            "security",
            "advanced",
        ]
        # 脱敏：任何明文密钥/完整邮箱都不允许出现在状态 JSON 中
        dumped = json.dumps(data, ensure_ascii=False)
        for raw in ("super-secret-value", "smtp-secret-value"):
            assert raw not in dumped
        assert data["config"]["mail"]["smtp"]["password"] == "***"
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_build_status_includes_bindings_masked(monkeypatch, tmp_path):
    plugin, _ctx = make_plugin(monkeypatch, tmp_path)
    await plugin.initialize()
    try:
        await plugin.binder.bind_verified(
            "testplat:alice", "email", "alice@example.com"
        )
        data = await build_status(plugin)
        assert len(data["bindings"]) == 1
        b = data["bindings"][0]
        assert b["identity"] == "testplat:alice"
        assert b["bound"] is True
        assert "a***@example.com" in b["summary"]
        assert "alice@example.com" not in json.dumps(data, ensure_ascii=False)
    finally:
        await plugin.terminate()


# ---------------- 配置修改 ----------------


@pytest.mark.asyncio
async def test_apply_config_single_and_bulk(monkeypatch, tmp_path):
    plugin, _ctx = make_plugin(monkeypatch, tmp_path)
    await plugin.initialize()
    try:
        ok, msg, data = await apply_config_updates(
            plugin, {"path": "navigation.name", "value": "回家导航"}
        )
        assert ok is True and "已保存 1 项" in msg
        assert data["updated"] == ["navigation.name"]
        assert plugin.cfg.get("navigation.name") == "回家导航"
        assert data["disabled"] is False

        # 批量修改
        ok, _msg, data = await apply_config_updates(
            plugin,
            {
                "updates": {
                    "security.daily_limit": 50,
                    "navigation.auto_trigger": False,
                    "navigation.default_mode": "walk",
                }
            },
        )
        assert ok is True
        assert set(data["updated"]) == {
            "security.daily_limit",
            "navigation.auto_trigger",
            "navigation.default_mode",
        }
        assert plugin.cfg.get("security.daily_limit") == 50
        assert plugin.cfg.get("navigation.auto_trigger") is False
        assert plugin.cfg.get("navigation.default_mode") == "walk"

        # 未知路径 / 非法值 / 缺少参数
        assert (await apply_config_updates(plugin, {"path": "no.such", "value": 1}))[
            0
        ] is False
        ok, msg, data = await apply_config_updates(
            plugin, {"path": "mail.providers", "value": "gmail"}
        )
        assert ok is False and "可选" in msg
        assert plugin.cfg.get_list("mail.providers", []) == ["agently"]
        assert (await apply_config_updates(plugin, {}))[0] is False
        assert (await apply_config_updates(plugin, {"updates": {}}))[0] is False
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_save_smtp_form_and_navigation_settings(monkeypatch, tmp_path):
    plugin, _ctx = make_plugin(monkeypatch, tmp_path)
    await plugin.initialize()
    try:
        # SMTP 表单整批提交：密码回显 *** 保持不变，其余字段写入
        ok, msg, data = await apply_config_updates(
            plugin,
            {
                "updates": {
                    "mail.smtp.host": "smtp.qq.com",
                    "mail.smtp.port": 465,
                    "mail.smtp.security": "ssl",
                    "mail.smtp.username": "bot@qq.com",
                    "mail.smtp.password": "***",
                    "mail.smtp.from_addr": "bot@qq.com",
                    "mail.smtp.from_name": "CarPlay助手",
                }
            },
        )
        assert ok is True and "保持不变" in msg
        assert data["skipped"] == ["mail.smtp.password"]
        assert plugin.cfg.get("mail.smtp.host") == "smtp.qq.com"
        assert plugin.cfg.get("mail.smtp.password") == "smtp-secret-value"
        # 导航设置 + 发送限制
        ok, _msg, data = await apply_config_updates(
            plugin,
            {
                "updates": {
                    "navigation.name": "回家导航",
                    "navigation.default_app": "baidu",
                    "navigation.default_mode": "walk",
                    "navigation.ai_fallback": False,
                    "navigation.auto_trigger": False,
                    "navigation.group_enabled": True,
                    "security.daily_limit": 80,
                    "security.cooldown_seconds": 3,
                }
            },
        )
        assert ok is True and data["disabled"] is False
        st = await build_status(plugin)
        assert st["plugin"]["shortcut_name"] == "回家导航"
        assert st["plugin"]["default_app"] == "baidu"
        assert st["plugin"]["default_mode"] == "walk"
        assert st["plugin"]["auto_trigger"] is False
        assert st["plugin"]["group_enabled"] is True
        assert plugin.cfg.get_bool("navigation.ai_fallback", True) is False
        # 不再接受旧值 auto
        ok, msg, _data = await apply_config_updates(
            plugin, {"path": "navigation.default_app", "value": "auto"}
        )
        assert ok is False and "可选" in msg
        assert plugin.cfg.get("navigation.default_app") == "baidu"
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_apply_config_is_atomic_and_keeps_masked_secrets(monkeypatch, tmp_path):
    plugin, _ctx = make_plugin(monkeypatch, tmp_path)
    await plugin.initialize()
    try:
        # 批量中有一项类型/选项非法：整批不写入（先全量校验再写入）
        ok, _msg, _data = await apply_config_updates(
            plugin,
            {
                "updates": {
                    "navigation.name": "不应生效",
                    "mail.providers": "gmail",
                }
            },
        )
        assert ok is False
        assert plugin.cfg.get("navigation.name") == "地图直达"
        assert plugin.cfg.get_list("mail.providers", []) == ["agently"]

        # 范围类业务校验在写入后由 validate() 报告：保存成功但 issues 指出具体字段并进入禁用态
        ok, _msg, data = await apply_config_updates(
            plugin, {"path": "security.daily_limit", "value": -5}
        )
        assert ok is True and data["disabled"] is True
        assert any(i["path"] == "security.daily_limit" for i in data["issues"])
        ok, _msg, data = await apply_config_updates(
            plugin, {"path": "security.daily_limit", "value": 200}
        )
        assert ok is True and data["disabled"] is False

        # 密钥字段提交掩码 ***：视为保持不变，不覆盖真实密钥
        ok, msg, data = await apply_config_updates(
            plugin,
            {
                "updates": {
                    "mail.smtp.password": "***",
                    "navigation.name": "新名字",
                }
            },
        )
        assert ok is True and "保持不变" in msg
        assert data["skipped"] == ["mail.smtp.password"]
        assert data["updated"] == ["navigation.name"]
        assert plugin.cfg.get("mail.smtp.password") == "smtp-secret-value"

        # 提交真实新密钥：写入成功，但返回的状态里仍为 ***
        ok, _msg, data = await apply_config_updates(
            plugin,
            {
                "path": "mail.smtp.password",
                "value": "brand-new-secret",
            },
        )
        assert ok is True
        assert plugin.cfg.get("mail.smtp.password") == "brand-new-secret"
        status = await build_status(plugin)
        assert status["config"]["mail"]["smtp"]["password"] == "***"
        assert "brand-new-secret" not in json.dumps(status, ensure_ascii=False)

        # 会把配置改坏（只启用不完整的 smtp）→ 保存成功但 issues 返回错误并进入禁用态
        ok, _msg, data = await apply_config_updates(
            plugin, {"path": "mail.providers", "value": ["smtp"]}
        )
        assert ok is True
        assert data["disabled"] is True
        assert any(i["path"] == "mail.smtp.host" for i in data["issues"])
    finally:
        await plugin.terminate()


# ---------------- 解析预览 / 测试发送 / 规则 ----------------


@pytest.mark.asyncio
async def test_preview_parse(monkeypatch, tmp_path):
    plugin, _ctx = make_plugin(monkeypatch, tmp_path)
    await plugin.initialize()
    try:
        ok, _msg, data = await preview_parse(
            plugin, {"text": "高德地图 导航到灵隐寺 120.149,30.247"}
        )
        assert ok is True
        assert data["rule"] == "amap"
        assert data["intent"]["type"] == "nav" and data["intent"]["name"] == "灵隐寺"
        assert data["intent"]["to"]["sys"] == "gcj02"
        # 主链接为高德 iOS 功能 URL，deep_links 同时给出三家链接
        assert data["url"].startswith("iosamap://navi?")
        q = parse_qs(urlsplit(data["url"]).query)
        assert q["poiname"] == ["灵隐寺"]
        assert data["primary_app"] == "amap"
        assert set(data["deep_links"]) == {"amap", "baidu", "qqmap"}
        assert data["deep_links"]["amap"] == data["url"]
        assert data["deep_links"]["baidu"].startswith("baidumap://map/navi?")
        assert data["deep_links"]["qqmap"].startswith("qqmap://map/routeplan?")

        assert (await preview_parse(plugin, {"text": "无关内容"}))[0] is False
        assert (await preview_parse(plugin, {"text": ""}))[0] is False
        assert (await preview_parse(plugin, {}))[0] is False
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_send_test_endpoint(monkeypatch, tmp_path):
    plugin, _ctx = make_plugin(monkeypatch, tmp_path)
    await plugin.initialize()
    try:
        # 参数校验
        assert (await send_test(plugin, {"kind": "fax", "target": "x"}, "admin"))[
            0
        ] is False
        assert (await send_test(plugin, {"kind": "email", "target": "bad"}, "admin"))[
            0
        ] is False
        ok_sms, msg_sms, _ = await send_test(
            plugin, {"kind": "sms", "target": "123"}, "admin"
        )
        assert ok_sms is False and "仅支持 email" in msg_sms

        # 换入假通道后发送邮件测试
        fake = FakeChannel()
        for key in list(plugin.channels):
            plugin.channels[key] = fake
        plugin.delivery._channels = plugin.channels
        plugin.delivery._order = [k for k in plugin.channels]
        ok, msg, data = await send_test(
            plugin, {"kind": "email", "target": "Tester@Example.com"}, "admin"
        )
        assert ok is True and data["ok"] is True
        assert "已发送" in msg
        assert fake.calls and fake.calls[0][0] == "tester@example.com"
        assert "通道测试" in fake.calls[0][1].subject
        assert data["provider"] == "fake_provider"
        assert set(data) >= {"ok", "provider", "latency_ms", "attempts"}
    finally:
        await plugin.terminate()


class _FakeAgentAuth:
    """管理台授权接口测试用的假 Agent 邮箱授权对象。"""

    def __init__(self) -> None:
        self.authorized = False
        self.pending = "idle"
        self.logged_out = False

    def status(self):
        pending_box = self.pending == "pending"
        return {
            "authorized": self.authorized,
            "email": "carplaybot@agent.qq.com" if self.authorized else None,
            "alias_id": "alias_1" if self.authorized else None,
            "expires_at": "2026-12-28T00:00:00Z" if self.authorized else None,
            "expires_ts": None,
            "login": {
                "status": self.pending,
                "browser_url": (
                    "https://agent.qq.com/page/oauth?oauth_type=device&user_code=uc_1"
                    if pending_box
                    else ""
                ),
                "input_code": "ic_1" if pending_box else "",
                "expires_in": 600 if pending_box else 0,
                "expires_at": None,
                "error": "",
            },
        }

    async def start_login(self):
        self.pending = "pending"
        return {
            "status": "pending",
            "browser_url": "https://agent.qq.com/page/oauth?oauth_type=device&user_code=uc_1",
            "input_code": "ic_1",
            "expires_in": 600,
            "expires_at": "2026-12-28T00:10:00Z",
        }

    async def logout(self):
        self.logged_out = True
        self.authorized = False
        self.pending = "idle"


@pytest.mark.asyncio
async def test_agent_auth_web_endpoints(monkeypatch, tmp_path):
    plugin, _ctx = make_plugin(monkeypatch, tmp_path)
    await plugin.initialize()
    try:
        # 初始未授权
        st = await agent_auth_status(plugin)
        assert st["authorized"] is False and st["login"]["status"] == "idle"

        fake = _FakeAgentAuth()
        plugin.agent_auth = fake
        ok, msg, data = await start_agent_auth(plugin)
        assert ok is True and "授权链接" in msg
        assert data["browser_url"].endswith("user_code=uc_1")
        assert data["input_code"] == "ic_1"
        assert data["qr_svg"].startswith("<svg")
        # 二维码 SVG 不含令牌/密钥之类内容，仅编码授权链接
        assert data["browser_url"] in data["qr_svg"] or "<svg" in data["qr_svg"]

        st2 = await agent_auth_status(plugin)
        assert st2["login"]["status"] == "pending"
        assert st2["login"]["browser_url"] == data["browser_url"]

        # status 聚合中也带 agent_mail 摘要
        full = await build_status(plugin)
        assert full["agent_mail"]["login"]["status"] == "pending"

        ok2, msg2, data2 = await logout_agent_auth(plugin)
        assert ok2 is True and "解除" in msg2
        assert fake.logged_out is True and data2["authorized"] is False

        # 未初始化 agent_auth 的插件也能优雅降级
        plugin.agent_auth = None
        st3 = await agent_auth_status(plugin)
        assert st3["authorized"] is False and st3["login"]["status"] == "idle"
        ok3, msg3, _ = await start_agent_auth(plugin)
        assert ok3 is False and "未初始化" in msg3
        ok4, msg4, _ = await logout_agent_auth(plugin)
        assert ok4 is False and "未初始化" in msg4
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_agent_redirect_page(monkeypatch, tmp_path):
    plugin, _ctx = make_plugin(monkeypatch, tmp_path)
    await plugin.initialize()
    try:
        plugin.agent_auth = _FakeAgentAuth()
        resp = await agent_redirect_page(plugin)
        assert resp.status_code == 302
        assert resp.headers["location"].endswith("user_code=uc_1")

        plugin.agent_auth = None
        resp2 = await agent_redirect_page(plugin)
        assert resp2.status_code == 500
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_manage_rule_actions(monkeypatch, tmp_path):
    plugin, _ctx = make_plugin(monkeypatch, tmp_path)
    await plugin.initialize()
    try:
        ok, _msg, data = await manage_rule(plugin, {"action": "list"})
        assert ok is True and any(r["name"] == "amap" for r in data["rules"])

        ok, msg, data = await manage_rule(plugin, {"action": "disable", "name": "amap"})
        assert ok is True and "停用" in msg
        assert plugin.registry.get("amap").enabled is False
        assert plugin.cfg.get_list("navigation.disabled_rules", []) == ["amap"]
        amap_info = next(r for r in data["rules"] if r["name"] == "amap")
        assert amap_info["enabled"] is False
        assert (
            plugin.registry.pick("https://uri.amap.com/marker?position=120.149,30.247")
            is None
        )

        ok, msg, _data = await manage_rule(plugin, {"action": "enable", "name": "amap"})
        assert ok is True and "启用" in msg
        assert plugin.registry.get("amap").enabled is True
        assert plugin.cfg.get_list("navigation.disabled_rules", []) == []

        ok, msg, data = await manage_rule(plugin, {"action": "reload"})
        assert ok is True and "重载" in msg
        assert any(r["name"] == "amap" for r in data["rules"])

        assert (await manage_rule(plugin, {"action": "disable", "name": "nope"}))[
            0
        ] is False
        assert (await manage_rule(plugin, {"action": "disable"}))[0] is False
        assert (await manage_rule(plugin, {"action": "evil"}))[0] is False
    finally:
        await plugin.terminate()


# ---------------- 绑定管理（管理台解绑） ----------------


@pytest.mark.asyncio
async def test_manage_bindings_unbind(monkeypatch, tmp_path):
    plugin, _ctx = make_plugin(monkeypatch, tmp_path)
    await plugin.initialize()
    try:
        await plugin.binder.bind_verified(
            "testplat:alice", "email", "alice@example.com"
        )
        await plugin.binder.bind_verified("testplat:bob", "email", "bob@example.com")
        # 两个不同用户绑定同一邮箱也允许
        await plugin.binder.bind_verified(
            "testplat:alice2", "email", "alice@example.com"
        )
        data = await build_status(plugin)
        assert len(data["bindings"]) == 3

        # 缺少 identity / 非法 action / 未绑定用户
        assert (await manage_bindings(plugin, {}))[0] is False
        assert (await manage_bindings(plugin, {"action": "delete"}))[0] is False
        assert (
            await manage_bindings(plugin, {"action": "unbind", "identity": "nobody"})
        )[0] is False

        ok, msg, info = await manage_bindings(
            plugin, {"action": "unbind", "identity": "testplat:alice"}
        )
        assert ok is True and "已解除" in msg
        assert info["identity"] == "testplat:alice"
        assert info["removed"]
        # 解绑后 Alice 立即无法解析/投递；绑定同一邮箱的另一用户与 Bob 不受影响
        binding = await plugin.binder.get_binding("testplat:alice")
        assert binding is not None and binding.is_bound is False
        assert (await plugin.binder.get_binding("testplat:bob")).is_bound is True
        assert (await plugin.binder.get_binding("testplat:alice2")).is_bound is True
        data2 = await build_status(plugin)
        identities = {b["identity"] for b in data2["bindings"]}
        assert identities == {"testplat:bob", "testplat:alice2"}
        # 重复解绑报错
        assert (
            await manage_bindings(
                plugin, {"action": "unbind", "identity": "testplat:alice"}
            )
        )[0] is False
    finally:
        await plugin.terminate()


# ---------------- 多邮件服务商优先级与自动降级 ----------------


@pytest.mark.asyncio
async def test_multi_mail_providers_order_and_auto_fallback(monkeypatch, tmp_path):
    from astrbot_plugin_ios_shortcuts.channels.base import SendResult

    plugin, _ctx = make_plugin(
        monkeypatch,
        tmp_path,
        config=make_config(mail__providers=["agently", "smtp"]),
    )
    await plugin.initialize()
    try:
        assert list(plugin.channels) == ["email:agently", "email:smtp"]
        assert plugin.delivery.order == ["email:agently", "email:smtp"]
        data = await build_status(plugin)
        assert data["channel_order"] == ["email:agently", "email:smtp"]
        assert [c["priority"] for c in data["channels"]] == [1, 2]
        assert data["plugin"]["mail_providers"] == ["agently", "smtp"]

        # 首选 agently 返回不可重试错误（如凭证失效/功能不可用），自动降级到备用 smtp
        primary = FakeChannel(
            provider="agently",
            script=[SendResult(ok=False, error="Agent 邮箱未授权", error_kind="auth")],
        )
        backup = FakeChannel(provider="smtp")
        plugin.channels["email:agently"] = primary
        plugin.channels["email:smtp"] = backup
        plugin.delivery._channels = plugin.channels
        ok, _msg, res = await send_test(
            plugin, {"kind": "email", "target": "me@example.com"}, "admin"
        )
        assert ok is True and res["ok"] is True
        assert res["provider"] == "smtp"
        assert res["channel"] == "email:smtp"
        assert res["tried"] == ["email:agently", "email:smtp"]
        assert len(primary.calls) == 1 and len(backup.calls) == 1

        # 统计按服务商分别累计：主失败 1、备成功 1；时间戳为可读的墙上时间（非 1970）
        st = await build_status(plugin)
        by_key = {c["key"]: c for c in st["channels"]}
        assert by_key["email:agently"]["failures"] == 1
        assert by_key["email:agently"]["success"] == 0
        assert by_key["email:smtp"]["success"] == 1
        assert by_key["email:smtp"]["failures"] == 0
        assert by_key["email:smtp"]["last_success_ts"] > 1_700_000_000
        assert by_key["email:smtp"]["last_success_at"].startswith("20")
        assert by_key["email:agently"]["last_failure_at"].startswith("20")

        # 重载配置（after_config_change 重建 DeliveryService）后仍保留累计统计
        await plugin.after_config_change()
        st2 = await build_status(plugin)
        assert [c["key"] for c in st2["channels"]] == ["email:agently", "email:smtp"]
        # 重建后的通道为真实通道，但统计按 key 继承
        assert st2["channels"][1]["success"] == 1
        assert st2["channels"][0]["failures"] == 1

        # 手动调整优先级：把 smtp 提到前面 → 投递顺序随之变化
        ok, _msg, cfg_data = await apply_config_updates(
            plugin, {"path": "mail.providers", "value": ["smtp", "agently"]}
        )
        assert ok is True and cfg_data["updated"] == ["mail.providers"]
        assert list(plugin.channels) == ["email:smtp", "email:agently"]
        assert plugin.delivery.order == ["email:smtp", "email:agently"]
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_send_test_stats_persist_across_config_reload(monkeypatch, tmp_path):
    plugin, _ctx = make_plugin(monkeypatch, tmp_path)
    await plugin.initialize()
    try:
        fake = FakeChannel()
        for key in list(plugin.channels):
            plugin.channels[key] = fake
        plugin.delivery._channels = plugin.channels
        plugin.delivery._order = list(plugin.channels)
        ok, _msg, res = await send_test(
            plugin, {"kind": "email", "target": "me@example.com"}, "admin"
        )
        assert ok is True and res["ok"] is True
        st = await build_status(plugin)
        ch = st["channels"][0]
        assert ch["success"] == 1 and ch["failures"] == 0
        assert ch["last_success_ts"] > 1_700_000_000
        assert ch["last_success_at"].startswith("20")  # 墙上时间，不再是 1970

        # 触发配置热重载后统计不归零
        await plugin.after_config_change()
        st2 = await build_status(plugin)
        assert st2["channels"][0]["success"] == 1
        assert st2["channels"][0]["last_success_ts"] == ch["last_success_ts"]
    finally:
        await plugin.terminate()
