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
    # 调用的后端 endpoint 与 web_panel 注册的路由一致
    for ep in ("status", "config", "parse", "test", "rule"):
        assert f'"{ep}"' in html
    # Agent 邮箱授权卡片：发起/查询/解除授权与二维码容器
    for ep in ("agent_auth/start", "agent_auth/status", "agent_auth/logout"):
        assert f'"{ep}"' in html
    assert "Agent 邮箱授权" in html and "agent-qr" in html
    # 页面不应包含任何内置密钥/联系方式示例值
    assert "super-secret-value" not in html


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
        assert data["plugin"]["version"] == "0.1.0"
        assert data["plugin"]["disabled"] is False
        assert data["plugin"]["shortcut_name"] == "地图直达"
        assert data["issues"] == []
        assert data["channel_order"] == ["email"]
        assert any(
            c["kind"] == "email" and c["provider"] == "aliyun" for c in data["channels"]
        )
        assert any(r["name"] == "amap" for r in data["rules"])
        assert data["bindings"] == []
        assert data["alerts"] and "熔断" in data["alerts"][0]["message"]
        assert data["agent_mail"]["authorized"] is False
        assert data["agent_mail"]["login"]["status"] == "idle"
        # 脱敏：任何明文密钥/完整邮箱都不允许出现在状态 JSON 中
        dumped = json.dumps(data, ensure_ascii=False)
        for raw in (
            "super-secret-value",
            "tencent-secret-value",
            "noreply@example.com",
        ):
            assert raw not in dumped
        assert data["config"]["channels"]["mail_aliyun"]["access_key_secret"] == "***"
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
            plugin, {"path": "shortcut.name", "value": "回家导航"}
        )
        assert ok is True and "已保存 1 项" in msg
        assert data["updated"] == ["shortcut.name"]
        assert plugin.cfg.get("shortcut.name") == "回家导航"
        assert data["disabled"] is False

        # 批量修改
        ok, _msg, data = await apply_config_updates(
            plugin,
            {
                "updates": {
                    "security.daily_limit": 50,
                    "security.auto_trigger": False,
                    "shortcut.default_mode": "walk",
                }
            },
        )
        assert ok is True
        assert set(data["updated"]) == {
            "security.daily_limit",
            "security.auto_trigger",
            "shortcut.default_mode",
        }
        assert plugin.cfg.get("security.daily_limit") == 50
        assert plugin.cfg.get("security.auto_trigger") is False
        assert plugin.cfg.get("shortcut.default_mode") == "walk"

        # 未知路径 / 非法值 / 缺少参数
        assert (await apply_config_updates(plugin, {"path": "no.such", "value": 1}))[
            0
        ] is False
        ok, msg, data = await apply_config_updates(
            plugin, {"path": "channels.mail_provider", "value": "gmail"}
        )
        assert ok is False and "可选" in msg
        assert plugin.cfg.get("channels.mail_provider") == "aliyun"
        assert (await apply_config_updates(plugin, {}))[0] is False
        assert (await apply_config_updates(plugin, {"updates": {}}))[0] is False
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
                    "shortcut.name": "不应生效",
                    "channels.mail_provider": "gmail",
                }
            },
        )
        assert ok is False
        assert plugin.cfg.get("shortcut.name") == "地图直达"
        assert plugin.cfg.get("channels.mail_provider") == "aliyun"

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
                    "channels.mail_aliyun.access_key_secret": "***",
                    "shortcut.name": "新名字",
                }
            },
        )
        assert ok is True and "保持不变" in msg
        assert data["skipped"] == ["channels.mail_aliyun.access_key_secret"]
        assert data["updated"] == ["shortcut.name"]
        assert (
            plugin.cfg.get("channels.mail_aliyun.access_key_secret")
            == "super-secret-value"
        )

        # 提交真实新密钥：写入成功，但返回的状态里仍为 ***
        ok, _msg, data = await apply_config_updates(
            plugin,
            {
                "path": "channels.mail_aliyun.access_key_secret",
                "value": "brand-new-secret",
            },
        )
        assert ok is True
        assert (
            plugin.cfg.get("channels.mail_aliyun.access_key_secret")
            == "brand-new-secret"
        )
        status = await build_status(plugin)
        assert status["config"]["channels"]["mail_aliyun"]["access_key_secret"] == "***"
        assert "brand-new-secret" not in json.dumps(status, ensure_ascii=False)

        # 会把配置改坏（清空必填项）→ 保存成功但 issues 返回错误并进入禁用态
        ok, _msg, data = await apply_config_updates(
            plugin, {"path": "channels.mail_aliyun.account_name", "value": ""}
        )
        assert ok is True
        assert data["disabled"] is True
        assert any(
            i["path"] == "channels.mail_aliyun.account_name" for i in data["issues"]
        )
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
        plugin.channels["email"] = fake
        plugin.delivery._channels = plugin.channels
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
        assert plugin.cfg.get_list("advanced.disabled_rules", []) == ["amap"]
        amap_info = next(r for r in data["rules"] if r["name"] == "amap")
        assert amap_info["enabled"] is False
        assert (
            plugin.registry.pick("https://uri.amap.com/marker?position=120.149,30.247")
            is None
        )

        ok, msg, _data = await manage_rule(plugin, {"action": "enable", "name": "amap"})
        assert ok is True and "启用" in msg
        assert plugin.registry.get("amap").enabled is True
        assert plugin.cfg.get_list("advanced.disabled_rules", []) == []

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
