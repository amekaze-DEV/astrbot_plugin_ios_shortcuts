"""投递通道测试（P4）：模板参数、URL 合规检查、SDK 延迟导入与缺包提示、错误分类。"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from astrbot_plugin_ios_shortcuts.channels import (
    ChannelError,
    MailAgentlyChannel,
    MailAliyunChannel,
    MailTencentChannel,
    Message,
    SmtpChannel,
    classify_message,
    lazy_import,
    render_email_body,
    render_email_html,
)
from astrbot_plugin_ios_shortcuts.channels.base import classify_exception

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


def _mod(monkeypatch, name: str, **attrs):
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    monkeypatch.setitem(sys.modules, name, mod)
    return mod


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
    assert "点击打开地图" in html
    assert SAMPLE_URL.replace("&", "&amp;") in html

    # 自定义按钮文案 + 其他地图 App 备选链接（HTML 与纯文本都展示原始 URL，便于复制）
    alt_url = (
        "baidumap://map/navi?location=30.247,120.149&coord_type=bd09ll&src=astrbot"
    )
    msg = make_msg()
    msg.url_label = "在高德地图中打开"
    msg.alt_links = [("百度地图", alt_url)]
    html2 = render_email_html(msg)
    assert "在高德地图中打开" in html2 and "其他地图 App：" in html2
    assert "百度地图：" in html2 and alt_url.replace("&", "&amp;") in html2
    plain = render_email_body(msg)
    assert "在高德地图中打开" in plain
    assert f"百度地图：{alt_url}" in plain


@pytest.mark.asyncio
async def test_smtp_build_and_send(monkeypatch):
    channel = SmtpChannel(
        {
            "host": "smtpdm.aliyun.com",
            "port": 465,
            "username": "noreply@example.com",
            "password": "pw",
            "from_addr": "noreply@example.com",
            "from_name": "地图直达",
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
    assert captured["kwargs"]["hostname"] == "smtpdm.aliyun.com"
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
    assert ok is False and "channels.smtp.host" in msg
    res = await channel.send("me@example.com", make_msg())
    assert res.ok is False and res.error_kind == "config"


@pytest.mark.asyncio
async def test_mail_aliyun_success_and_missing_sdk(monkeypatch):
    calls = []

    class _FakeReq:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class FakeClient:
        def __init__(self, config):
            self.config = config

        def single_send_mail(self, req):
            calls.append(req)
            return SimpleNamespace(
                body=SimpleNamespace(env_id="ENV-1", request_id="REQ-1")
            )

    _mod(monkeypatch, "alibabacloud_dm20151123.client", Client=FakeClient)
    _mod(monkeypatch, "alibabacloud_dm20151123.models", SingleSendMailRequest=_FakeReq)
    _mod(
        monkeypatch,
        "alibabacloud_tea_openapi.models",
        Config=lambda **kw: SimpleNamespace(**kw),
    )

    channel = MailAliyunChannel(
        {
            "access_key_id": "AK",
            "access_key_secret": "SK",
            "account_name": "noreply@example.com",
            "address_type": 1,
            "from_alias": "地图直达",
            "reply_to_address": True,
        }
    )
    res = await channel.send("me@example.com", make_msg())
    assert res.ok is True and res.provider_msg_id == "ENV-1"
    req = calls[0]
    assert req.to_address == "me@example.com"
    assert req.account_name == "noreply@example.com"
    assert SAMPLE_URL in req.text_body
    assert SAMPLE_URL.replace("&", "&amp;") in req.html_body

    for name in (
        "alibabacloud_dm20151123.client",
        "alibabacloud_dm20151123.models",
        "alibabacloud_tea_openapi.models",
    ):
        monkeypatch.setitem(sys.modules, name, None)
    hint = await channel.send("me@example.com", make_msg())
    assert hint.ok is False and hint.error_kind == "config"
    assert "pip install alibabacloud-dm20151123" in hint.error


@pytest.mark.asyncio
async def test_mail_tencent_requires_template_and_sends_template_data(monkeypatch):
    bare = MailTencentChannel(
        {
            "secret_id": "SID",
            "secret_key": "SKEY",
            "region": "ap-guangzhou",
            "from_email_address": "noreply@example.com",
            "template_id": "",
        }
    )
    res = await bare.send("me@example.com", make_msg())
    assert res.ok is False and res.error_kind == "config"
    assert "template_id" in res.error and "模板" in res.error

    calls = []

    class FakeReq:
        pass

    class FakeClient:
        def __init__(self, cred, region):
            self.cred = cred
            self.region = region

        def SendEmail(self, req):
            calls.append(req)
            return SimpleNamespace(RequestId="SES-REQ-1")

    _mod(
        monkeypatch,
        "tencentcloud.common.credential",
        Credential=lambda sid, skey: SimpleNamespace(sid=sid, skey=skey),
    )
    _mod(monkeypatch, "tencentcloud.ses.v20201002.ses_client", SesClient=FakeClient)
    _mod(
        monkeypatch,
        "tencentcloud.ses.v20201002.models",
        SendEmailRequest=FakeReq,
        Template=lambda template_id, template_data: SimpleNamespace(
            template_id=template_id, template_data=template_data
        ),
    )
    channel = MailTencentChannel(
        {
            "secret_id": "SID",
            "secret_key": "SKEY",
            "region": "ap-guangzhou",
            "from_email_address": "noreply@example.com",
            "template_id": "12345",
        }
    )
    ok, _ = await channel.health_check()
    assert ok
    sent = await channel.send("me@example.com", make_msg())
    assert sent.ok is True and sent.provider_msg_id == "SES-REQ-1"
    req = calls[0]
    assert req.Destination == ["me@example.com"]
    assert req.TriggerType == 1
    assert req.Template.template_id == "12345"
    data = json.loads(req.Template.template_data)
    assert data["url"] == SAMPLE_URL
    assert data["name"] == "西湖风景名胜区"
    assert "高德地图" in data["subject"]


# ---------------- QQ Agent 邮箱（agently-cli 子进程通道） ----------------


def _fake_cli(tmp_path: Path) -> Path:
    cli = tmp_path / "agently-cli"
    cli.write_text("#!/bin/sh\n", encoding="utf-8")
    return cli


@pytest.mark.asyncio
async def test_mail_agently_send_builds_html_and_parses_success(monkeypatch, tmp_path):
    cli = _fake_cli(tmp_path)
    channel = MailAgentlyChannel({"cli_path": str(cli), "timeout_seconds": 18})
    calls = []

    async def fake_run(exe, args, *, timeout, cwd=None):
        calls.append(
            {
                "exe": exe,
                "args": list(args),
                "timeout": timeout,
                "cwd": cwd,
                "body": (Path(cwd) / "body.html").read_text(encoding="utf-8"),
            }
        )
        return (
            0,
            json.dumps({"ok": True, "data": {"queued": True, "message_id": "msg_123"}}),
            "",
        )

    monkeypatch.setattr(channel, "_run_cli", fake_run)
    res = await channel.send("me@example.com", make_msg())
    assert res.ok is True and res.provider_msg_id == "msg_123"
    call = calls[0]
    assert call["exe"] == str(cli)
    assert call["timeout"] == 18.0
    args = call["args"]
    assert args[:2] == ["message", "+send"]
    assert args[args.index("--to") + 1] == "me@example.com"
    assert args[args.index("--body-file") + 1] == "./body.html"
    assert args[args.index("--body-format") + 1] == "html"
    assert "--confirmed" in args
    assert "高德地图" in args[args.index("--subject") + 1]
    # 写入 body.html 的 HTML 含主按钮与纯文本备选链接
    assert SAMPLE_URL.replace("&", "&amp;") in call["body"]
    assert "点击打开地图" in call["body"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rc, out, err, expected_kind, expected_retryable",
    [
        (
            3,
            json.dumps(
                {
                    "ok": False,
                    "error": {"type": "auth", "message": "authorization required"},
                }
            ),
            "",
            "auth",
            False,
        ),
        (
            7,
            json.dumps(
                {
                    "ok": False,
                    "error": {"type": "rate_limit", "message": "too many requests"},
                }
            ),
            "",
            "rate_limit",
            True,
        ),
        (
            1,
            json.dumps(
                {"ok": False, "error": {"type": "server_error", "message": "internal"}}
            ),
            "",
            "network",
            True,
        ),
        (
            2,
            json.dumps(
                {
                    "ok": False,
                    "error": {"type": "invalid_request", "message": "bad recipient"},
                }
            ),
            "",
            "config",
            False,
        ),
        (
            6,
            json.dumps(
                {"ok": False, "error": {"type": "rejected", "message": "blacklisted"}}
            ),
            "",
            "unknown",
            False,
        ),
        (
            0,
            json.dumps(
                {
                    "ok": True,
                    "data": {
                        "confirmation_required": True,
                        "confirmation_token": "ctk_x",
                    },
                }
            ),
            "",
            "config",
            False,
        ),
    ],
)
async def test_mail_agently_error_mapping(
    monkeypatch, tmp_path, rc, out, err, expected_kind, expected_retryable
):
    channel = MailAgentlyChannel({"cli_path": str(_fake_cli(tmp_path))})

    async def fake_run(exe, args, *, timeout, cwd=None):
        return rc, out, err

    monkeypatch.setattr(channel, "_run_cli", fake_run)
    res = await channel.send("me@example.com", make_msg())
    assert res.ok is False
    assert res.error_kind == expected_kind
    assert res.retryable is expected_retryable
    assert res.error


@pytest.mark.asyncio
async def test_mail_agently_timeout_and_missing_cli(monkeypatch, tmp_path):
    missing = MailAgentlyChannel({"cli_path": str(tmp_path / "no-such-cli")})
    ok, msg = await missing.health_check()
    assert ok is False and "agently-cli" in msg
    res = await missing.send("me@example.com", make_msg())
    assert res.ok is False and res.error_kind == "config"

    channel = MailAgentlyChannel({"cli_path": str(_fake_cli(tmp_path))})

    async def boom(exe, args, *, timeout, cwd=None):
        raise TimeoutError

    monkeypatch.setattr(channel, "_run_cli", boom)
    timed = await channel.send("me@example.com", make_msg())
    assert timed.ok is False
    assert timed.error_kind == "network" and timed.retryable is True


@pytest.mark.asyncio
async def test_mail_agently_health_check_reads_auth_status(monkeypatch, tmp_path):
    channel = MailAgentlyChannel({"cli_path": str(_fake_cli(tmp_path))})
    seen = {}

    async def fake_run(exe, args, *, timeout, cwd=None):
        seen["args"] = list(args)
        return (
            0,
            json.dumps(
                {"ok": True, "data": {"logged_in": True, "status": "logged_in"}}
            ),
            "",
        )

    monkeypatch.setattr(channel, "_run_cli", fake_run)
    ok, msg = await channel.health_check()
    assert ok is True and "已授权" in msg
    assert seen["args"] == ["auth", "status"]

    async def unauthed(exe, args, *, timeout, cwd=None):
        return (
            0,
            json.dumps(
                {"ok": True, "data": {"logged_in": False, "status": "not_logged_in"}}
            ),
            "",
        )

    monkeypatch.setattr(channel, "_run_cli", unauthed)
    ok2, msg2 = await channel.health_check()
    assert ok2 is False and "auth login" in msg2


@pytest.mark.asyncio
async def test_mail_agently_real_subprocess_roundtrip(tmp_path):
    cli = tmp_path / "agently-cli"
    cli.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "message" ]; then\n'
        '  printf \'%s\' \'{"ok":true,"data":{"queued":true}}\'\n'
        "  exit 0\n"
        "fi\n"
        'printf \'%s\' \'{"ok":true,"data":{"logged_in":true,"status":"logged_in"}}\'\n',
        encoding="utf-8",
    )
    cli.chmod(0o755)
    channel = MailAgentlyChannel({"cli_path": str(cli), "timeout_seconds": 10})
    ok, _msg = await channel.health_check()
    assert ok is True
    res = await channel.send("me@example.com", make_msg())
    assert res.ok is True and res.provider_msg_id is None


def test_build_channels_agently_provider():
    from astrbot_plugin_ios_shortcuts.channels import build_channels

    built = build_channels(make_config(channels__mail_provider="agently"))
    assert set(built) == {"email"}
    assert built["email"].provider == "agently"
    assert built["email"].name == "mail_agently"


# ---------------- 通道构造器注册表（P6 扩展机制） ----------------


def test_build_channels_from_registry_and_extension():
    from astrbot_plugin_ios_shortcuts.channels import (
        build_channels,
        register_channel,
        registered_channels,
    )
    from astrbot_plugin_ios_shortcuts.channels.base import _CHANNEL_BUILDERS, dig_config

    # 内置通道全部通过 @register_channel 登记（短信链路已移除，仅保留邮件类）
    registered = registered_channels()
    for key in (
        ("email", "smtp"),
        ("email", "aliyun"),
        ("email", "tencent"),
        ("email", "agently"),
    ):
        assert key in registered, f"未登记通道: {key}"
    for key in (("sms", "aliyun"), ("sms", "tencent"), ("sms", "baidu")):
        assert key not in registered, f"短信通道应已移除: {key}"

    # 默认配置：邮件 aliyun → 仅构建 email
    default_channels = build_channels(make_config())
    assert set(default_channels) == {"email"}
    assert default_channels["email"].provider == "aliyun"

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
