"""插件入口测试（P2/P8）：/sc 指令组、监听器、向导、端到端流程与降级。"""

from __future__ import annotations

import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from astrbot_plugin_ios_shortcuts.main import IosShortcutsPlugin

from tests.conftest import FakeChannel, FakeEvent, collect, make_config

IDENTITY = "testplat:user-1"
ADMIN = FakeEvent("x", sender_id="admin-1")


@pytest.fixture
def make_plugin(tmp_path, monkeypatch):
    def _make(config=None, data_name="data"):
        monkeypatch.setenv("IOS_SHORTCUTS_DATA_DIR", str(tmp_path / data_name))
        return IosShortcutsPlugin(
            SimpleNamespace(), config if config is not None else make_config()
        )

    return _make


def swap_email_channel(plugin, script=None):
    fake = FakeChannel(script=script)
    keys = [k for k in list(plugin.channels) if k.split(":", 1)[0] == "email"]
    if not keys:
        keys = ["email:test"]
        plugin.channels["email:test"] = fake
    for key in keys:
        plugin.channels[key] = fake
    plugin.delivery._channels = plugin.channels
    plugin.delivery._order = [
        k for k in plugin.channels if k.split(":", 1)[0] == "email"
    ]
    return fake


async def bind_email(plugin, identity=IDENTITY, email="me@example.com"):
    await plugin.binder.bind_verified(identity, "email", email)


# ---------------- 初始化与指令 ----------------


@pytest.mark.asyncio
async def test_initialize_builds_components(make_plugin):
    p = make_plugin()
    await p.initialize()
    try:
        assert p.disabled is False
        assert "email:agently" in p.channels
        assert p.channels["email:agently"].provider == "agently"
        assert p.dispatcher is not None and p.delivery is not None
        names = {r.name for r in p.registry.all()}
        assert {"amap", "baidu", "qqmap"} <= names
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_configured_group_and_commands_registered():
    from astrbot.core.star.star_handler import star_handlers_registry

    handlers = [h.handler_name for h in star_handlers_registry]
    for name in (
        "sc_parse",
        "sc_bind",
        "sc_confirm",
        "sc_test",
        "sc_doctor",
        "sc_contract",
        "sc_config",
        "sc_setup",
        "sc_rule",
        "sc_agent",
        "on_any_message",
        "ios_shortcuts_get_config",
        "ios_shortcuts_set_config",
        "ios_shortcuts_test_channel",
        "ios_shortcuts_binding_status",
        "ios_shortcuts_rule_scaffold",
    ):
        assert name in handlers, f"handler 未注册: {name}"


@pytest.mark.asyncio
async def test_sc_parse_command_preview(make_plugin):
    p = make_plugin()
    await p.initialize()
    try:
        ev = FakeEvent("")
        out = await collect(
            p.sc_parse(
                ev,
                "https://uri.amap.com/marker?position=120.149,30.247&name=%E8%A5%BF%E6%B9%96",
            )
        )
        text = "\n".join(out)
        assert "【解析结果】" in text
        assert "iOS 功能 URL（高德地图" in text
        assert "iosamap://path?" in text and "dlat=30.247" in text
        assert "其他地图 App：" in text and "baidumap://map/direction?" in text
        assert "30.247000,120.149000 [gcj02]" in text
        # 只预览不发送
        assert p.channels["email:agently"].__class__.__name__ != "FakeChannel"

        bad = await collect(p.sc_parse(ev, "完全无关的文字"))
        assert any("未匹配或解析失败" in t for t in bad)

        usage = await collect(p.sc_parse(ev, ""))
        assert any("用法" in t for t in usage)
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_sc_contract_and_doctor(make_plugin):
    p = make_plugin()
    await p.initialize()
    try:
        contract_text = "\n".join(await collect(p.sc_contract(FakeEvent(""))))
        assert "shortcuts://" not in contract_text
        assert (
            "iosamap://navi" in contract_text
            and "iosamap://path" in contract_text
            and "baidumap://map/direction" in contract_text
            and "qqmap://map/routeplan" in contract_text
        )

        doctor = "\n".join(await collect(p.sc_doctor(FakeEvent(""))))
        assert "配置校验" in doctor and "通道状态" in doctor
        assert "标签名：地图直达" in doctor
        assert "6) 绑定状态：" in doctor and "未绑定" in doctor

        # 已绑定用户的自检报告显示脱敏后的绑定状态
        await bind_email(p, identity="testplat:viewer", email="viewer@example.com")
        doctor2 = "\n".join(
            await collect(p.sc_doctor(FakeEvent("", sender_id="viewer")))
        )
        assert "v***@example.com" in doctor2 and "viewer@example.com" not in doctor2
    finally:
        await p.terminate()


class _FakeAgentAuth:
    """插件内 /sc agent 命令测试用的假授权对象。"""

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
                    "https://agent.qq.com/page/oauth?oauth_type=device&user_code=uc_cmd"
                    if pending_box
                    else ""
                ),
                "input_code": "ic_cmd" if pending_box else "",
                "expires_in": 600 if pending_box else 0,
                "expires_at": None,
                "error": "",
            },
        }

    async def start_login(self):
        self.pending = "pending"
        return {
            "status": "pending",
            "browser_url": "https://agent.qq.com/page/oauth?oauth_type=device&user_code=uc_cmd",
            "input_code": "ic_cmd",
            "expires_in": 600,
            "expires_at": "2026-12-28T00:10:00Z",
        }

    async def get_primary_alias(self, force=False):
        return {
            "alias_id": "alias_1",
            "email": "carplaybot@agent.qq.com",
            "name": "carplaybot",
        }

    async def logout(self):
        self.logged_out = True
        self.authorized = False
        self.pending = "idle"

    async def close(self):
        return None


@pytest.mark.asyncio
async def test_sc_agent_command(make_plugin):
    p = make_plugin()
    await p.initialize()
    try:
        fake = _FakeAgentAuth()
        p.agent_auth = fake

        denied = "\n".join(
            await collect(p.sc_agent(FakeEvent("", sender_id="u1"), "login"))
        )
        assert "仅管理员" in denied

        login = "\n".join(await collect(p.sc_agent(ADMIN, "login")))
        assert "user_code=uc_cmd" in login and "ic_cmd" in login

        pending = "\n".join(await collect(p.sc_agent(ADMIN, "status")))
        assert "未授权" in pending and "uc_cmd" in pending

        fake.authorized = True
        fake.pending = "idle"
        authed = "\n".join(await collect(p.sc_agent(ADMIN, "status")))
        assert "已授权" in authed and "carplaybot@agent.qq.com" in authed

        out = "\n".join(await collect(p.sc_agent(ADMIN, "logout")))
        assert "已解除" in out and fake.logged_out is True

        bad = "\n".join(await collect(p.sc_agent(ADMIN, "what")))
        assert "用法" in bad
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_setup_wizard_agently_skips_credentials_and_enables(
    monkeypatch, tmp_path
):
    from types import SimpleNamespace

    from astrbot_plugin_ios_shortcuts.services import agent_mail_auth as ama

    monkeypatch.setenv("IOS_SHORTCUTS_DATA_DIR", str(tmp_path / "data"))
    ama.reset_agent_mail_auth_instances()
    p = IosShortcutsPlugin(SimpleNamespace(), make_config(mail__providers=[]))
    await p.initialize()
    try:
        admin_ev = FakeEvent("", sender_id="admin-1", admin=True)
        await collect(p.sc_setup(admin_ev))
        reply = await p.wizard.handle("testplat:admin-1", "1")
        assert reply is not None
        assert "QQ Agent 邮箱" in reply and "插件内 OAuth" in reply
        assert "/sc agent login" in reply
        assert p.cfg.get_list("mail.providers", []) == ["agently"]
        assert p.wizard.sessions["testplat:admin-1"]["step"] == "ask_test"
    finally:
        await p.terminate()
        ama.reset_agent_mail_auth_instances()


@pytest.mark.asyncio
async def test_sc_config_admin_only_and_masking(make_plugin):
    p = make_plugin()
    await p.initialize()
    try:
        non_admin = FakeEvent("", sender_id="user-1", admin=False)
        out = await collect(p.sc_config(non_admin, "show"))
        assert any("仅管理员" in t for t in out)

        shown = "\n".join(await collect(p.sc_config(ADMIN, "show")))
        assert "super-secret-value" not in shown
        assert "***" in shown
        assert "地图直达" in shown

        got = "\n".join(await collect(p.sc_config(ADMIN, "get mail.smtp.password")))
        assert '"***"' in got and "smtp-secret-value" not in got

        unknown = "\n".join(await collect(p.sc_config(ADMIN, "get no.such.path")))
        assert "未知配置项" in unknown

        updated = "\n".join(
            await collect(p.sc_config(ADMIN, "set navigation.name 回家导航"))
        )
        assert "✅" in updated and p.cfg.get("navigation.name") == "回家导航"

        bad_val = "\n".join(
            await collect(p.sc_config(ADMIN, "set mail.providers gmail"))
        )
        assert "❌" in bad_val and p.cfg.get_list("mail.providers", []) == ["agently"]

        reset = "\n".join(await collect(p.sc_config(ADMIN, "unset navigation.name")))
        assert "地图直达" in reset and p.cfg.get("navigation.name") == "地图直达"

        usage = "\n".join(await collect(p.sc_config(ADMIN, "")))
        assert "用法" in usage
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_sc_rule_management(make_plugin):
    p = make_plugin()
    await p.initialize()
    try:
        listed = "\n".join(await collect(p.sc_rule(FakeEvent(""), "list")))
        assert "amap" in listed and "baidu" in listed and "qqmap" in listed

        denied = "\n".join(
            await collect(p.sc_rule(FakeEvent("", sender_id="user-1"), "disable amap"))
        )
        assert "仅管理员" in denied

        disabled = "\n".join(await collect(p.sc_rule(ADMIN, "disable amap")))
        assert "已停用" in disabled
        assert p.registry.get("amap").enabled is False
        assert "amap" in p.cfg.get_list("navigation.disabled_rules", [])
        assert (
            p.registry.pick("https://uri.amap.com/marker?position=120.149,30.247")
            is None
        )

        enabled = "\n".join(await collect(p.sc_rule(ADMIN, "enable amap")))
        assert "已启用" in enabled and p.registry.get("amap").enabled is True

        reloaded = "\n".join(await collect(p.sc_rule(ADMIN, "reload")))
        assert "规则已重载" in reloaded

        scaffold = "\n".join(await collect(p.sc_rule(ADMIN, "scaffold mymap")))
        assert (
            "@register_rule" in scaffold
            and 'name = "mymap"' in scaffold
            and "MymapRule" in scaffold
        )

        missing = "\n".join(await collect(p.sc_rule(ADMIN, "disable not_exist")))
        assert "不存在" in missing
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_sc_bind_and_confirm_flow(make_plugin):
    p = make_plugin()
    await p.initialize()
    try:
        fake = swap_email_channel(p)
        ev = FakeEvent("", sender_id="u-bind")
        out = "\n".join(await collect(p.sc_bind(ev, "me@example.com")))
        assert "验证码已发送到 m***@example.com" in out
        assert len(fake.calls) == 1
        to, msg = fake.calls[0]
        assert to == "me@example.com" and "验证码" in msg.subject
        code = re.search(r"(\d{6})", msg.text).group(1)

        wrong = FakeEvent("", sender_id="u-bind")
        bad = "\n".join(
            await collect(
                p.sc_confirm(wrong, "000000" if code != "000000" else "111111")
            )
        )
        assert "验证码不正确" in bad

        ok = "\n".join(
            await collect(p.sc_confirm(FakeEvent("", sender_id="u-bind"), code))
        )
        assert "绑定成功" in ok and "m***@example.com" in ok
        binding = await p.binder.get_binding("testplat:u-bind")
        assert binding is not None and binding.email == "me@example.com"

        usage = "\n".join(await collect(p.sc_bind(FakeEvent(""), "")))
        assert "用法" in usage
        bad_fmt = "\n".join(await collect(p.sc_bind(FakeEvent(""), "not-valid")))
        assert "邮箱格式不正确" in bad_fmt
        # 短信链路已移除：手机号不再支持绑定
        phone = "\n".join(await collect(p.sc_bind(FakeEvent(""), "13800001111")))
        assert "邮箱格式不正确" in phone
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_sc_test_command(make_plugin):
    p = make_plugin()
    await p.initialize()
    try:
        unbound = "\n".join(await collect(p.sc_test(FakeEvent("", sender_id="u-none"))))
        assert "/sc bind" in unbound

        await bind_email(p)
        fake = swap_email_channel(p)
        ok = "\n".join(await collect(p.sc_test(FakeEvent("", sender_id="user-1"))))
        assert "测试消息已通过" in ok and "m***@example.com" in ok
        assert len(fake.calls) == 1 and "通道测试" in fake.calls[0][1].subject
    finally:
        await p.terminate()


# ---------------- 自动监听与端到端 ----------------


@pytest.mark.asyncio
async def test_e2e_amap_nav_message_to_email(make_plugin):
    """端到端：模拟一条高德导航分享消息，断言 URL 正确且完成投递。"""
    p = make_plugin()
    await p.initialize()
    try:
        await bind_email(p)
        fake = swap_email_channel(p)
        ev = FakeEvent("高德地图 导航到灵隐寺 120.149,30.247")
        out = await collect(p.on_any_message(ev))
        assert len(out) == 1
        assert "已发送到 m***@example.com" in out[0]
        assert "me@example.com" not in out[0]
        assert ev.stopped is True
        to, msg = fake.calls[0]
        assert to == "me@example.com"
        # 邮件里的主链接直接是高德 iOS 功能 URL（iosamap://navi…），不再是 shortcuts://
        assert msg.url.startswith("iosamap://navi?")
        q = parse_qs(urlsplit(msg.url).query, keep_blank_values=True)
        assert q["poiname"] == ["灵隐寺"]
        assert q["lat"] == ["30.247"] and q["lon"] == ["120.149"]
        assert q["dev"] == ["0"]
        assert "灵隐寺" in msg.subject and "高德地图" in msg.subject
        assert msg.url_label == "导航到"
        # 正文精简为同一行「导航到 URL」，无其他多余字符
        assert msg.text == f"导航到 {msg.url}"
        assert "baidumap://" not in msg.html and "qqmap://" not in msg.html
        assert "西湖风景名胜区" not in msg.html  # 正文不含目的地名称说明等
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_listener_ignores_commands_and_unrelated_and_group(make_plugin):
    p = make_plugin()
    await p.initialize()
    try:
        await bind_email(p)
        fake = swap_email_channel(p)
        # 指令消息（原始文本以 / 开头）必须跳过，不能把 "/sc parse 高德地图" 当地图分享
        cmd_ev = FakeEvent(
            "sc parse 高德地图 导航 西湖", raw="/sc parse 高德地图 导航 西湖"
        )
        assert await collect(p.on_any_message(cmd_ev)) == []
        assert cmd_ev.stopped is False
        # 普通聊天静默
        assert await collect(p.on_any_message(FakeEvent("中午吃什么"))) == []
        # 群聊默认不响应
        group_ev = FakeEvent("高德地图 导航到灵隐寺 120.149,30.247", private=False)
        assert await collect(p.on_any_message(group_ev)) == []
        assert fake.calls == []
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_listener_plain_chat_passes_through_without_reply_or_stop(make_plugin):
    """普通对话不产生回复、不终止事件，交回默认处理器与 LLM 流程。"""
    p = make_plugin()
    await p.initialize()
    try:
        fake = swap_email_channel(p)
        for text in (
            "你好",
            "今天天气怎么样",
            "我在市中心等你",
            "我想去学校",
            "帮我看看 https://example.com 这个链接",
            "怎么去学校",
            "导航好用吗",
            "导航到底准不准",
            "导航到天安门",
            "这个区域的路很堵",
            "老城区的路很窄",
            "下班顺路买点菜",
            "我明天前往上海出差",
            "分享的位置我打不开",
            "北京城市道路很堵",
            "这个城市道路很堵",
            "我们市这条路很堵",
            "咱们市新修路",
            "这个地区2号线的地铁很方便",
            "全市1号文件",
            "本市1号政策",
            "杭州市文三路",
            "地址：什么意思",
            "地址：不详",
            "地址：未知",
            "地址：同上",
            "位置：随便",
            "位置：发错了",
            "坐标：没有",
            "灵隐寺",
            "百度一下你就知道",
            "高德地图和百度地图哪个好",
            "腾讯视频会员怎么退",
            "www.baidu.com",
            "https://notamap.com/place/1",
            "https://maps.company.com/place/1",
        ):
            ev = FakeEvent(text)
            assert await collect(p.on_any_message(ev)) == []
            assert ev.stopped is False
        assert fake.calls == []
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_listener_send_failure_reports_error_not_crash(make_plugin):
    from astrbot_plugin_ios_shortcuts.channels.base import SendResult

    p = make_plugin()
    await p.initialize()
    try:
        await bind_email(p)
        swap_email_channel(
            p,
            script=[
                SendResult(
                    ok=False,
                    error="upstream 503 unavailable",
                    error_kind="network",
                    retryable=False,
                )
            ],
        )
        ev = FakeEvent("高德地图 导航到灵隐寺 120.149,30.247")
        out = await collect(p.on_any_message(ev))
        text = "\n".join(out)
        assert "解析成功但发送失败" in text
        assert "upstream 503 unavailable" in text
        assert ev.stopped is True
        # 插件仍存活，未崩溃
        assert p.dispatcher is not None
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_disabled_state_on_bad_config_still_loads_and_parses(make_plugin):
    bad = make_config(mail__providers=["smtp"])
    p = make_plugin(bad)
    await p.initialize()
    try:
        assert p.disabled is True
        assert p.issues
        # 非分享消息不触发禁用提示、不终止事件
        for text in (
            "你好",
            "怎么去学校",
            "百度一下你就知道",
            "腾讯视频会员怎么退",
            "www.baidu.com",
        ):
            ev = FakeEvent(text)
            assert await collect(p.on_any_message(ev)) == []
            assert ev.stopped is False
        ev = FakeEvent("高德地图 导航到灵隐寺 120.149,30.247")
        out = "\n".join(await collect(p.on_any_message(ev)))
        assert "禁用状态" in out and ev.stopped is True
        # /sc parse 仍可用（优雅降级）
        preview = "\n".join(
            await collect(
                p.sc_parse(FakeEvent(""), "高德地图 导航到灵隐寺 120.149,30.247")
            )
        )
        assert "iosamap://navi?" in preview
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_initialize_exception_is_isolated(make_plugin, monkeypatch):
    import astrbot_plugin_ios_shortcuts.main as main_mod

    def boom(*args, **kwargs):
        raise RuntimeError("channels broken")

    monkeypatch.setattr(main_mod, "build_channels", boom)
    p = make_plugin()
    await p.initialize()  # 不得抛出异常
    try:
        assert p.disabled is True
        assert p.channels == {}
    finally:
        await p.terminate()


# ---------------- /sc setup 向导 ----------------


@pytest.mark.asyncio
async def test_setup_wizard_does_not_swallow_real_share(make_plugin):
    """真实分享不进入向导提示，仍按地图分享处理。"""
    p = make_plugin()
    await p.initialize()
    try:
        await bind_email(p, "testplat:admin-1")
        fake = swap_email_channel(p)
        admin_ev = lambda text: FakeEvent(text, sender_id="admin-1")
        await collect(p.sc_setup(admin_ev("")))
        assert p.wizard.has_session("testplat:admin-1")
        ev = admin_ev("高德地图 导航到灵隐寺 120.149,30.247")
        out = "\n".join(await collect(p.on_any_message(ev)))
        assert "已发送到" in out and "请回复数字" not in out
        assert ev.stopped is True and len(fake.calls) == 1
        assert p.wizard.has_session("testplat:admin-1")
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_setup_wizard_smtp_flow(make_plugin):
    p = make_plugin(make_config(mail__providers=[]))
    await p.initialize()
    try:
        admin_ev = lambda text: FakeEvent(text, sender_id="admin-1")
        started = "\n".join(await collect(p.sc_setup(admin_ev(""))))
        assert "配置向导" in started and "选择邮件服务商" in started

        async def reply(text: str) -> str:
            ev = admin_ev(text)
            out = await collect(p.on_any_message(ev))
            assert ev.stopped is True
            return "\n".join(out)

        assert "SMTP 服务器地址" in await reply("2")
        assert "SMTP 端口" in await reply("smtp.example.com")
        assert "加密方式" in await reply("587")
        assert "SMTP 用户名" in await reply("starttls")
        assert "SMTP 密码" in await reply("-")
        assert "发件人邮箱地址" in await reply("-")
        step = await reply("bot@example.com")
        assert "凭证已保存" in step and "测试邮件" in step
        assert "要绑定的收件邮箱" in await reply("n")
        assert "自动触发" in await reply("跳过")
        done = await reply("n")
        assert "配置向导完成" in done

        assert p.cfg.get_list("mail.providers", []) == ["smtp"]
        assert p.cfg.get("mail.smtp.host") == "smtp.example.com"
        assert p.cfg.get("mail.smtp.port") == 587
        assert p.cfg.get("mail.smtp.security") == "starttls"
        assert p.cfg.get("mail.smtp.from_addr") == "bot@example.com"
        assert p.cfg.get("navigation.auto_trigger") is False
        assert p.channels["email:smtp"].provider == "smtp"
        assert p.wizard.has_session("testplat:admin-1") is False
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_setup_wizard_cancel_and_invalid_input(make_plugin):
    p = make_plugin()
    await p.initialize()
    try:
        ev = FakeEvent("", sender_id="admin-1")
        await collect(p.sc_setup(ev))
        assert p.wizard.has_session("testplat:admin-1")
        bad = "\n".join(
            await collect(p.on_any_message(FakeEvent("abc", sender_id="admin-1")))
        )
        assert "请回复数字" in bad
        cancelled = "\n".join(
            await collect(p.on_any_message(FakeEvent("取消", sender_id="admin-1")))
        )
        assert "已取消" in cancelled
        assert p.wizard.has_session("testplat:admin-1") is False
        # 非管理员无法启动
        denied = "\n".join(await collect(p.sc_setup(FakeEvent("", sender_id="user-1"))))
        assert "仅管理员" in denied
    finally:
        await p.terminate()
