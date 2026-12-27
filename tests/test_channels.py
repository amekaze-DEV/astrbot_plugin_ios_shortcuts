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
    SmsAliyunChannel,
    SmsBaiduChannel,
    SmsTencentChannel,
    SmtpChannel,
    classify_message,
    contains_url,
    lazy_import,
    render_email_html,
)
from astrbot_plugin_ios_shortcuts.channels.base import classify_exception

from tests.conftest import FakeChannel, make_config, sample_intent

SHORTCUT_URL = "shortcuts://run-shortcut?name=%E5%9C%B0%E5%9B%BE%E7%9B%B4%E8%BE%BE&input=text&text=%7B%22v%22%3A1%7D"


def make_msg(url: str | None = SHORTCUT_URL) -> Message:
    return Message(
        subject="[地图直达] 高德地图·导航 → 西湖风景名胜区",
        text="目的地：西湖风景名胜区\n点击下方链接触发捷径。",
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


# ---------------- URL 合规检查 / 错误分类 ----------------


def test_contains_url():
    assert contains_url("https://example.com/x")
    assert contains_url("shortcuts://run-shortcut?name=x")
    assert contains_url("www.example.com")
    assert contains_url("点我 example.com/path 看看")
    assert not contains_url("西湖风景名胜区")
    assert not contains_url("高德地图 导航 3.5公里")
    assert not contains_url("")
    assert not contains_url(None)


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


# ---------------- 阿里云短信 ----------------


class _FakeReq:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def _install_aliyun_sms(monkeypatch, calls, code="OK", message="OK"):
    class FakeClient:
        def __init__(self, config):
            self.config = config

        def send_sms(self, req):
            calls.append(req)
            return SimpleNamespace(
                body=SimpleNamespace(
                    code=code, message=message, biz_id="BIZ-1", request_id="REQ-1"
                )
            )

    _mod(monkeypatch, "alibabacloud_dysmsapi20170525.client", Client=FakeClient)
    _mod(monkeypatch, "alibabacloud_dysmsapi20170525.models", SendSmsRequest=_FakeReq)
    _mod(
        monkeypatch,
        "alibabacloud_tea_openapi.models",
        Config=lambda **kw: SimpleNamespace(**kw),
    )


@pytest.mark.asyncio
async def test_sms_aliyun_success_and_template_params(monkeypatch):
    calls = []
    _install_aliyun_sms(monkeypatch, calls)
    channel = SmsAliyunChannel(
        {"access_key_id": "AK", "access_key_secret": "SK"},
        {
            "sign_name": "地图直达",
            "template_id": "SMS_123",
            "template_params": "app,type,name",
            "name_max_len": 10,
        },
    )
    ok, _ = await channel.health_check()
    assert ok

    res = await channel.send("13800001111", make_msg())
    assert res.ok is True
    assert res.provider_msg_id == "BIZ-1"
    req = calls[0]
    assert req.phone_numbers == "13800001111"
    assert req.sign_name == "地图直达" and req.template_code == "SMS_123"
    assert req.out_id == "dedup-key-001"
    params = json.loads(req.template_param)
    assert params == {"app": "高德地图", "type": "导航", "name": "西湖风景名胜区"}
    # 模板变量里绝不能出现 URL
    assert all(not contains_url(v) for v in params.values())
    assert channel.supports_url is False


@pytest.mark.asyncio
async def test_sms_aliyun_error_classification(monkeypatch):
    cases = [
        ("isv.BUSINESS_LIMIT_CONTROL", "触发分钟级流控", "quota", True),
        ("isv.AMOUNT_NOT_ENOUGH", "余额不足", "quota", False),
        ("isv.SMS_TEMPLATE_ILLEGAL", "模板未审核", "template", False),
        ("InvalidAccessKeyId.NotFound", "bad ak", "auth", False),
    ]
    channel = SmsAliyunChannel(
        {"access_key_id": "AK", "access_key_secret": "SK"},
        {"sign_name": "地图直达", "template_id": "SMS_123"},
    )
    for code, message, kind, retryable in cases:
        calls = []
        _install_aliyun_sms(monkeypatch, calls, code=code, message=message)
        res = await channel.send("13800001111", make_msg())
        assert res.ok is False
        assert res.error_kind == kind
        assert res.retryable is retryable


@pytest.mark.asyncio
async def test_sms_url_in_template_variables_is_blocked():
    # 用户把 url 配进模板变量：渲染前必须拦截并提示改用邮件通道
    channel = SmsAliyunChannel(
        {"access_key_id": "AK", "access_key_secret": "SK"},
        {
            "sign_name": "地图直达",
            "template_id": "SMS_123",
            "template_params": "type,url",
        },
    )
    res = await channel.send("13800001111", make_msg())
    assert res.ok is False
    assert res.error_kind == "template"
    assert res.retryable is False
    assert "不允许链接" in res.error and "邮件" in res.error

    tn = SmsTencentChannel(
        {"secret_id": "S", "secret_key": "K", "sdk_app_id": "2400"},
        {"sign_name": "地图直达", "template_id": "T1", "template_params": "name,link"},
    )
    res_tn = await tn.send("13800001111", make_msg(url="https://a.com/x"))
    assert res_tn.ok is False and res_tn.error_kind == "template"

    bd = SmsBaiduChannel(
        {"access_key_id": "AK", "secret_access_key": "SK", "signature_id": "SIG"},
        {"sign_name": "地图直达", "template_id": "T1", "template_params": "name,url"},
    )
    res_bd = await bd.send("13800001111", make_msg())
    assert res_bd.ok is False and res_bd.error_kind == "template"


@pytest.mark.asyncio
async def test_sms_missing_sdk_gives_install_hint(monkeypatch):
    for name in (
        "alibabacloud_dysmsapi20170525.client",
        "alibabacloud_dysmsapi20170525.models",
        "alibabacloud_tea_openapi.models",
    ):
        monkeypatch.setitem(sys.modules, name, None)
    channel = SmsAliyunChannel(
        {"access_key_id": "AK", "access_key_secret": "SK"},
        {"sign_name": "地图直达", "template_id": "SMS_123"},
    )
    res = await channel.send("13800001111", make_msg())
    assert res.ok is False
    assert res.error_kind == "config"
    assert "pip install alibabacloud-dysmsapi20170525" in res.error


@pytest.mark.asyncio
async def test_sms_missing_common_config():
    channel = SmsAliyunChannel({"access_key_id": "AK", "access_key_secret": "SK"}, {})
    res = await channel.send("13800001111", make_msg())
    assert res.ok is False and res.error_kind == "config"
    assert "channels.sms_common.sign_name" in res.error


# ---------------- 腾讯云短信 ----------------


def _install_tencent_sms(monkeypatch, calls, code="Ok", message="send success"):
    class FakeReq:
        pass

    class FakeClient:
        def __init__(self, cred, region):
            self.cred = cred
            self.region = region

        def SendSms(self, req):
            calls.append(req)
            return SimpleNamespace(
                SendStatusSet=[
                    SimpleNamespace(Code=code, Message=message, SerialNo="SER-1")
                ],
                RequestId="REQ-1",
            )

    _mod(
        monkeypatch,
        "tencentcloud.common.credential",
        Credential=lambda sid, skey: SimpleNamespace(sid=sid, skey=skey),
    )
    _mod(monkeypatch, "tencentcloud.sms.v20210111.sms_client", SmsClient=FakeClient)
    _mod(monkeypatch, "tencentcloud.sms.v20210111.models", SendSmsRequest=FakeReq)


@pytest.mark.asyncio
async def test_sms_tencent_success(monkeypatch):
    calls = []
    _install_tencent_sms(monkeypatch, calls)
    channel = SmsTencentChannel(
        {
            "secret_id": "SID",
            "secret_key": "SKEY",
            "sdk_app_id": "2400006666",
            "region": "ap-guangzhou",
        },
        {
            "sign_name": "地图直达",
            "template_id": "1110",
            "template_params": "app,type,name",
        },
    )
    res = await channel.send("13800001111", make_msg())
    assert res.ok is True and res.provider_msg_id == "SER-1"
    req = calls[0]
    assert req.SmsSdkAppId == "2400006666"
    assert req.PhoneNumberSet == ["+8613800001111"]
    assert req.TemplateParamSet == ["高德地图", "导航", "西湖风景名胜区"]
    assert req.SessionContext == "dedup-key-001"
    assert req.TemplateId == "1110"


@pytest.mark.asyncio
async def test_sms_tencent_errors(monkeypatch):
    channel = SmsTencentChannel(
        {"secret_id": "SID", "secret_key": "SKEY", "sdk_app_id": "2400006666"},
        {"sign_name": "地图直达", "template_id": "1110"},
    )
    for code, msg, kind, retryable in (
        (
            "FailedOperation.InsufficientBalanceInSmsPackage",
            "套餐包余量不足",
            "quota",
            False,
        ),
        ("AuthFailure.SecretIdNotFound", "secret id not found", "auth", False),
        (
            "FailedOperation.TemplateIncorrectOrUnapproved",
            "template not approved",
            "template",
            False,
        ),
        (
            "LimitExceeded.PhoneNumberThirtySecondLimit",
            "frequency limit",
            "quota",
            True,
        ),
    ):
        calls = []
        _install_tencent_sms(monkeypatch, calls, code=code, message=msg)
        res = await channel.send("13800001111", make_msg())
        assert res.ok is False
        assert res.error_kind == kind and res.retryable is retryable


# ---------------- 百度智能云短信 ----------------


def _install_baidu_sms(monkeypatch, calls, response):
    class FakeClient:
        def __init__(self, config):
            self.config = config

        def send_message(self, **kwargs):
            calls.append(kwargs)
            return response

    _mod(monkeypatch, "baidubce.services.sms.sms_client", SmsClient=FakeClient)
    _mod(
        monkeypatch,
        "baidubce.bce_client_configuration",
        BceClientConfiguration=lambda **kw: SimpleNamespace(**kw),
    )
    _mod(
        monkeypatch,
        "baidubce.auth.bce_credentials",
        BceCredentials=lambda ak, sk: SimpleNamespace(ak=ak, sk=sk),
    )


@pytest.mark.asyncio
async def test_sms_baidu_success_and_error(monkeypatch):
    calls = []
    _install_baidu_sms(
        monkeypatch, calls, {"code": "0", "message": "success", "requestId": "RID-1"}
    )
    channel = SmsBaiduChannel(
        {"access_key_id": "AK", "secret_access_key": "SK", "signature_id": "SIG-1"},
        {
            "sign_name": "地图直达",
            "template_id": "TPL-1",
            "template_params": "app,name",
        },
    )
    res = await channel.send("13800001111", make_msg())
    assert res.ok is True and res.provider_msg_id == "RID-1"
    kw = calls[0]
    assert kw["signature_id"] == "SIG-1" and kw["template_id"] == "TPL-1"
    assert kw["mobile"] == "13800001111"
    assert kw["content_var_dict"] == {"app": "高德地图", "name": "西湖风景名胜区"}

    calls.clear()
    _install_baidu_sms(
        monkeypatch,
        calls,
        {"code": "1105", "message": "template not approved", "requestId": "R2"},
    )
    bad = await channel.send("13800001111", make_msg())
    assert bad.ok is False and bad.error_kind == "template"


@pytest.mark.asyncio
async def test_sms_baidu_missing_sdk_hint(monkeypatch):
    for name in (
        "baidubce.services.sms.sms_client",
        "baidubce.bce_client_configuration",
        "baidubce.auth.bce_credentials",
    ):
        monkeypatch.setitem(sys.modules, name, None)
    channel = SmsBaiduChannel(
        {"access_key_id": "AK", "secret_access_key": "SK", "signature_id": "SIG-1"},
        {"sign_name": "地图直达", "template_id": "TPL-1"},
    )
    res = await channel.send("13800001111", make_msg())
    assert res.ok is False and res.error_kind == "config"
    assert "pip install bce-python-sdk" in res.error


# ---------------- 邮件通道 ----------------


def test_render_email_html_contains_button_and_plain_link():
    html = render_email_html(make_msg())
    assert f'href="{SHORTCUT_URL.replace("&", "&amp;")}"' in html
    assert "点击触发捷径" in html
    assert "shortcuts://run-shortcut?name=" in html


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
    assert SHORTCUT_URL in plain
    assert SHORTCUT_URL.replace("&", "&amp;") in html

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
    assert SHORTCUT_URL in req.text_body
    assert "shortcuts://" in req.html_body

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
    assert data["url"] == SHORTCUT_URL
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
    # 写入 body.html 的 HTML 含快捷指令按钮与纯文本备选链接
    assert "shortcuts://run-shortcut" in call["body"]
    assert "点击触发捷径" in call["body"]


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

    # 内置通道全部通过 @register_channel 登记
    registered = registered_channels()
    for key in (
        ("email", "smtp"),
        ("email", "aliyun"),
        ("email", "tencent"),
        ("email", "agently"),
        ("sms", "aliyun"),
        ("sms", "tencent"),
        ("sms", "baidu"),
    ):
        assert key in registered, f"未登记通道: {key}"

    # 默认配置：邮件 aliyun；短信 none → 仅构建 email
    default_channels = build_channels(make_config())
    assert set(default_channels) == {"email"}
    assert default_channels["email"].provider == "aliyun"

    # 配置开启短信后自动构建
    cfg2 = make_config(
        channels__sms_provider="tencent",
        channels__sms_common__sign_name="地图直达",
        channels__sms_common__template_id="1110",
        channels__sms_tencent__sdk_app_id="2400666",
    )
    built = build_channels(cfg2)
    assert set(built) == {"email", "sms"}
    assert built["sms"].provider == "tencent"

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
