"""投递通道测试（P4）：模板参数、URL 合规检查、SDK 延迟导入与缺包提示、错误分类。"""

from __future__ import annotations

import json

import httpx
import pytest
from astrbot_plugin_ios_shortcuts.channels import (
    ChannelError,
    MailAgentlyChannel,
    Message,
    SmtpChannel,
    classify_message,
    lazy_import,
    render_email_body,
    render_email_html,
)
from astrbot_plugin_ios_shortcuts.channels.base import classify_exception
from astrbot_plugin_ios_shortcuts.services.agent_mail_auth import AgentMailAuthError

from tests.conftest import FakeChannel, make_config, sample_intent

SAMPLE_URL = "iosamap://navi?sourceApplication=astrbot&poiname=%E8%A5%BF%E6%B9%96&lat=30.247&lon=120.149&dev=0&style=2"


def make_msg(url: str | None = SAMPLE_URL) -> Message:
    return Message(
        subject="[地图直达] 高德地图·导航 → 西湖风景名胜区",
        text="目的地：西湖风景名胜区\n点击下方链接，在 iPhone 上用高德地图打开。",
        url=url,
        intent=sample_intent(),
        dedup_key="dedup-key-001",
    )


# ---------------- 错误分类 ----------------


@pytest.mark.parametrize(
    "code, msg, kind, retryable",
    [
        ("isv.BUSINESS_LIMIT_CONTROL", "触发流控", "quota", True),
        ("Throttling", "too many requests", "quota", True),
        ("isv.AMOUNT_NOT_ENOUGH", "账户余额不足", "quota", False),
        (
            "InvalidAccessKeyId.NotFound",
            "Specified access key is not found",
            "auth",
            False,
        ),
        ("AuthFailure.SecretIdNotFound", "secret id not found", "auth", False),
        ("isv.SMS_TEMPLATE_ILLEGAL", "模板未审核", "template", False),
        (
            "FailedOperation.TemplateIncorrectOrUnapproved",
            "template not approved",
            "template",
            False,
        ),
        ("InternalError", "read timeout", "network", True),
        ("InternalError", "connection reset by peer", "network", True),
        ("Weird", "something odd", "unknown", False),
    ],
)
def test_classify_message(code, msg, kind, retryable):
    k, r, hint = classify_message(code, msg)
    assert (k, r) == (kind, retryable)
    assert hint


def test_classify_exception_redacts_contacts():
    exc = RuntimeError("send to 13800001111 / me@qq.com failed: connection reset")
    kind, retryable, hint = classify_exception(exc)
    assert kind == "network" and retryable is True
    assert "13800001111" not in hint
    assert "me@qq.com" not in hint
    assert "138****1111" in hint


# ---------------- 延迟导入 ----------------


def test_lazy_import_missing_has_install_hint():
    with pytest.raises(ChannelError) as exc:
        lazy_import(
            "definitely_missing_pkg_xyz_123.client", "definitely-missing-pkg-xyz"
        )
    msg = str(exc.value)
    assert "pip install definitely-missing-pkg-xyz" in msg
    assert exc.value.kind == "config"


# ---------------- 邮件通道 ----------------


def test_render_email_html_contains_button_and_plain_link():
    html = render_email_html(make_msg())
    assert f'href="{SAMPLE_URL.replace("&", "&amp;")}"' in html
    assert "导航到 <a href=" in html
    assert SAMPLE_URL.replace("&", "&amp;") in html
    # 正文大幅精简：同一行「导航到 URL」，不出现主题、目的地、说明、备选链接等任何多余内容
    assert "西湖风景名胜区" not in html
    assert "其他地图 App" not in html and "若按钮无法点击" not in html

    # 纯文本正文就是同一行「导航到 URL」
    plain = render_email_body(make_msg())
    assert plain == f"导航到 {SAMPLE_URL}\n"

    # 自定义前缀文案
    msg = make_msg()
    msg.url_label = "去这里"
    assert render_email_body(msg) == f"去这里 {SAMPLE_URL}\n"
    assert "去这里 <a href=" in render_email_html(msg)


@pytest.mark.asyncio
async def test_smtp_build_and_send(monkeypatch):
    channel = SmtpChannel(
        {
            "host": "smtp.qq.com",
            "port": 465,
            "username": "noreply@example.com",
            "password": "pw",
            "from_addr": "noreply@example.com",
            "from_name": "CarPlay助手",
            "security": "ssl",
        }
    )
    ok, _ = await channel.health_check()
    assert ok
    msg = channel.build_message("me@example.com", make_msg())
    assert msg["To"] == "me@example.com"
    assert "高德地图" in msg["Subject"]
    assert "me@example.com" not in (msg["Subject"] or "")
    plain = msg.get_body(preferencelist=("plain",)).get_content()
    html = msg.get_body(preferencelist=("html",)).get_content()
    assert SAMPLE_URL in plain
    assert SAMPLE_URL.replace("&", "&amp;") in html

    captured = {}

    async def fake_send(message, **kwargs):
        captured["message"] = message
        captured["kwargs"] = kwargs

    import aiosmtplib

    monkeypatch.setattr(aiosmtplib, "send", fake_send)
    res = await channel.send("me@example.com", make_msg())
    assert res.ok is True
    assert res.provider_msg_id
    assert captured["kwargs"]["hostname"] == "smtp.qq.com"
    assert captured["kwargs"]["use_tls"] is True
    assert captured["kwargs"]["start_tls"] is False

    async def fail_auth(message, **kwargs):
        raise RuntimeError("535 5.7.8 Authentication failed")

    monkeypatch.setattr(aiosmtplib, "send", fail_auth)
    failed = await channel.send("me@example.com", make_msg())
    assert (
        failed.ok is False and failed.error_kind == "auth" and failed.retryable is False
    )

    async def fail_timeout(message, **kwargs):
        raise TimeoutError("connect timed out")

    monkeypatch.setattr(aiosmtplib, "send", fail_timeout)
    timed = await channel.send("me@example.com", make_msg())
    assert (
        timed.ok is False and timed.error_kind == "network" and timed.retryable is True
    )


@pytest.mark.asyncio
async def test_smtp_missing_config():
    channel = SmtpChannel({"host": "", "from_addr": ""})
    ok, msg = await channel.health_check()
    assert ok is False and "mail.smtp.host" in msg
    res = await channel.send("me@example.com", make_msg())
    assert res.ok is False and res.error_kind == "config"


# ---------------- QQ Agent 邮箱（插件内 OAuth + HTTP 直连通道） ----------------


class _FakeResp:
    def __init__(self, status_code=200, body=None, text=""):
        self.status_code = status_code
        self._body = body
        self.content = b"x" if body is not None or text else b""
        self.text = (
            text
            if text
            else (json.dumps(body, ensure_ascii=False) if body is not None else "")
        )

    def json(self):
        if self._body is None:
            raise ValueError("no json body")
        return self._body


class _FakeAgentAuth:
    def __init__(
        self,
        *,
        authorized=True,
        pending=False,
        email="carplaybot@agent.qq.com",
        alias_id="alias_test_1",
        resp=None,
        exc=None,
    ):
        self.authorized = authorized
        self.pending = pending
        self.email = email
        self.alias_id = alias_id
        self.resp = resp if resp is not None else _FakeResp(200, {"queued": True})
        self.exc = exc
        self.calls = []

    def status(self):
        return {
            "authorized": self.authorized,
            "email": self.email if self.authorized else None,
            "alias_id": self.alias_id if self.authorized else None,
            "expires_at": None,
            "expires_ts": None,
            "login": {
                "status": "pending" if self.pending else "idle",
                "browser_url": (
                    "https://agent.qq.com/page/oauth?oauth_type=device&user_code=uc_x"
                    if self.pending
                    else ""
                ),
                "input_code": "ic_123456" if self.pending else "",
                "expires_in": 600 if self.pending else 0,
                "expires_at": None,
                "error": "",
            },
        }

    async def get_primary_alias(self, *, force=False):
        if not self.authorized:
            raise AgentMailAuthError("QQ Agent 邮箱尚未授权", kind="auth")
        return {"alias_id": self.alias_id, "email": self.email, "name": "carplaybot"}

    async def api_request(self, method, path, *, json_body=None, timeout=None):
        self.calls.append(
            {
                "method": method,
                "path": path,
                "json_body": json_body,
                "timeout": timeout,
            }
        )
        if self.exc is not None:
            raise self.exc
        return self.resp


@pytest.mark.asyncio
async def test_mail_agently_send_posts_html_to_api_and_success():
    auth = _FakeAgentAuth(
        resp=_FakeResp(200, {"queued": True, "message_id": "msg_123"})
    )
    channel = MailAgentlyChannel({"timeout_seconds": 18}, auth=auth)
    res = await channel.send("me@example.com", make_msg())
    assert res.ok is True and res.provider_msg_id == "msg_123"
    call = auth.calls[0]
    assert call["method"] == "POST"
    assert call["path"] == "/v1/aliases/alias_test_1/messages/send"
    assert call["timeout"] == 18.0
    payload = call["json_body"]
    assert payload["to"] == [{"email": "me@example.com"}]
    assert payload["body_format"] == "HTML"
    assert payload["skip_confirmation"] is True
    assert "高德地图" in payload["subject"]
    assert SAMPLE_URL.replace("&", "&amp;") in payload["body"]
    assert "导航到 <a href=" in payload["body"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status_code, body, text, expected_kind, expected_retryable",
    [
        (401, {"error": {"message": "invalid token"}}, "", "auth", False),
        (403, {"message": "forbidden"}, "", "auth", False),
        (429, {"message": "rate limit exceeded"}, "", "rate_limit", True),
        (500, {"message": "internal error"}, "", "network", True),
        (400, {"message": "bad recipient"}, "", "config", False),
        (422, {"message": "invalid parameter"}, "", "config", False),
        (418, {"message": "teapot"}, "", "unknown", False),
        (200, {"queued": False}, "", "unknown", False),
        (502, None, "Bad Gateway", "network", True),
    ],
)
async def test_mail_agently_error_mapping(
    status_code, body, text, expected_kind, expected_retryable
):
    auth = _FakeAgentAuth(resp=_FakeResp(status_code, body, text))
    channel = MailAgentlyChannel({}, auth=auth)
    res = await channel.send("me@example.com", make_msg())
    assert res.ok is False
    assert res.error_kind == expected_kind
    assert res.retryable is expected_retryable
    assert res.error


@pytest.mark.asyncio
async def test_mail_agently_unauthorized_and_network_errors():
    # 未授权：health_check 提示授权方式；send 返回 auth 错误且不发请求
    unauth = _FakeAgentAuth(authorized=False)
    channel = MailAgentlyChannel({}, auth=unauth)
    ok, msg = await channel.health_check()
    assert ok is False and "未授权" in msg and "agent login" in msg
    res = await channel.send("me@example.com", make_msg())
    assert res.ok is False and res.error_kind == "auth" and res.retryable is False
    assert unauth.calls == []

    # 等待授权确认中
    pending = _FakeAgentAuth(authorized=False, pending=True)
    ok2, msg2 = await MailAgentlyChannel({}, auth=pending).health_check()
    assert ok2 is False and "等待授权确认" in msg2

    # 传输层超时 → network 可重试
    timed = _FakeAgentAuth(exc=httpx.TimeoutException("timeout"))
    res_t = await MailAgentlyChannel({}, auth=timed).send("me@example.com", make_msg())
    assert res_t.ok is False
    assert res_t.error_kind == "network" and res_t.retryable is True

    # AgentMailAuthError 透传分类
    net_err = _FakeAgentAuth(
        exc=AgentMailAuthError("Agent 邮箱网络异常", kind="network", retryable=True)
    )
    res_n = await MailAgentlyChannel({}, auth=net_err).send(
        "me@example.com", make_msg()
    )
    assert res_n.ok is False
    assert res_n.error_kind == "network" and res_n.retryable is True


@pytest.mark.asyncio
async def test_mail_agently_health_check_authorized():
    auth = _FakeAgentAuth(authorized=True, email="carplaybot@agent.qq.com")
    ok, msg = await MailAgentlyChannel({}, auth=auth).health_check()
    assert ok is True and "已授权" in msg and "carplaybot@agent.qq.com" in msg


def test_build_channels_agently_provider():
    from astrbot_plugin_ios_shortcuts.channels import build_channels

    built = build_channels(make_config(mail__providers=["agently"]))
    assert set(built) == {"email:agently"}
    assert built["email:agently"].provider == "agently"
    assert built["email:agently"].name == "mail_agently"


def test_build_channels_multiple_mail_providers_keep_priority_order():
    from astrbot_plugin_ios_shortcuts.channels import build_channels

    built = build_channels(make_config(mail__providers=["smtp", "agently"]))
    # 字典插入顺序即优先级顺序（mail.providers 的顺序）
    assert list(built) == ["email:smtp", "email:agently"]
    assert built["email:smtp"].provider == "smtp"
    assert built["email:agently"].provider == "agently"
    # 默认配置（mail.providers=["agently"]）→ email:agently
    assert list(build_channels(make_config())) == ["email:agently"]
    # 显式空列表 → 不构建任何邮件通道
    assert build_channels(make_config(mail__providers=[])) == {}

    # 旧配置兼容：没有 mail.providers 时回退读取 channels.mail_providers / channels.mail_provider
    legacy_cfg = make_config()
    legacy_cfg.pop("mail")
    legacy_cfg["channels"] = {"mail_providers": ["agently", "smtp"]}
    assert list(build_channels(legacy_cfg)) == ["email:agently", "email:smtp"]
    legacy_single = make_config()
    legacy_single.pop("mail")
    legacy_single["channels"] = {"mail_provider": "agently"}
    assert list(build_channels(legacy_single)) == ["email:agently"]
    legacy_none = make_config()
    legacy_none.pop("mail")
    legacy_none["channels"] = {"mail_provider": "none"}
    assert build_channels(legacy_none) == {}


# ---------------- 通道构造器注册表（P6 扩展机制） ----------------


def test_build_channels_from_registry_and_extension():
    from astrbot_plugin_ios_shortcuts.channels import (
        build_channels,
        register_channel,
        registered_channels,
    )
    from astrbot_plugin_ios_shortcuts.channels.base import _CHANNEL_BUILDERS, dig_config

    # 内置通道全部通过 @register_channel 登记（仅保留 agently / smtp 两家邮件服务商）
    registered = registered_channels()
    for key in (("email", "smtp"), ("email", "agently")):
        assert key in registered, f"未登记通道: {key}"
    for key in (
        ("email", "aliyun"),
        ("email", "tencent"),
        ("sms", "aliyun"),
        ("sms", "tencent"),
        ("sms", "baidu"),
    ):
        assert key not in registered, f"通道应已移除: {key}"

    # 默认配置：邮件 agently → 构建 email:agently
    default_channels = build_channels(make_config())
    assert set(default_channels) == {"email:agently"}
    assert default_channels["email:agently"].provider == "agently"

    # 扩展：新增一个自定义 kind 通道，仅需继承 Channel + @register_channel，不改核心代码
    @register_channel("webhook", "ntfy_test")
    def _build_ntfy(config, *, timeout=12.0):
        topic = str(dig_config(config, "channels", "ntfy_topic", default="") or "")
        if not topic:
            return None
        return FakeChannel(name="ntfy", provider="ntfy_test", kind="webhook")

    try:
        cfg3 = make_config(
            channels__webhook_provider="ntfy_test", channels__ntfy_topic="mytopic"
        )
        extended = build_channels(cfg3)
        assert "webhook" in extended and extended["webhook"].provider == "ntfy_test"
        assert ("webhook", "ntfy_test") in registered_channels()
        # 未配置 topic → 构造器返回 None → 不构建
        cfg4 = make_config(channels__webhook_provider="ntfy_test")
        assert "webhook" not in build_channels(cfg4)
        # provider=none 时即使配置了 topic 也不构建
        cfg5 = make_config(
            channels__webhook_provider="none", channels__ntfy_topic="mytopic"
        )
        assert "webhook" not in build_channels(cfg5)
    finally:
        _CHANNEL_BUILDERS.pop(("webhook", "ntfy_test"), None)
