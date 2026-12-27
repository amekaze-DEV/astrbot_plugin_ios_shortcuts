"""日志脱敏测试（硬约束 4）。"""

from __future__ import annotations

from astrbot_plugin_ios_shortcuts.core.redact import (
    is_secret_key,
    mask_email,
    mask_phone,
    mask_secret,
    mask_target,
    redact_text,
    safe_mapping,
)


def test_mask_phone_variants():
    assert mask_phone("13800001111") == "138****1111"
    assert mask_phone("+86 138-0000-1111") == "138****1111"
    assert mask_phone("8613800001111") == "138****1111"
    assert mask_phone("12345") == "*****"
    assert mask_phone("") == ""
    assert mask_phone(None) == ""


def test_mask_email_variants():
    assert mask_email("me@qq.com") == "m***@qq.com"
    assert mask_email("a@qq.com") == "*@qq.com"
    assert mask_email("Alice.Bob@Example.COM") == "A***@Example.COM"
    assert mask_email("not-an-email") == "***"
    assert mask_email("") == ""


def test_mask_secret_and_target():
    assert mask_secret("super-secret") == "***"
    assert mask_secret("") == ""
    assert mask_secret(None) == ""
    assert mask_target("email", "me@qq.com") == "m***@qq.com"
    assert mask_target("sms", "13800001111") == "138****1111"
    assert mask_target("push", "some-id") == "some-id"


def test_redact_text_finds_contacts_in_free_text():
    text = "发送给 me@qq.com 和 13800001111 失败，凭证 LTAI5tSecret 不应出现"
    out = redact_text(text)
    assert "me@qq.com" not in out
    assert "13800001111" not in out
    assert "m***@qq.com" in out
    assert "138****1111" in out


def test_safe_mapping_nested():
    data = {
        "password": "p@ss",
        "access_key_secret": "sec",
        "phone": "13800001111",
        "from_addr": "noreply@example.com",
        "nested": {"secret_id": "AKID123", "note": "联系 me@qq.com"},
        "items": [{"api_key": "k1", "name": "普通文本"}],
    }
    out = safe_mapping(data)
    assert out["password"] == "***"
    assert out["access_key_secret"] == "***"
    assert out["phone"] == "138****1111"
    assert out["from_addr"] == "n***@example.com"
    assert out["nested"]["secret_id"] == "***"
    assert out["nested"]["note"] == "联系 m***@qq.com"
    assert out["items"][0]["api_key"] == "***"
    assert out["items"][0]["name"] == "普通文本"
    # 原始数据不被修改
    assert data["password"] == "p@ss"


def test_is_secret_key():
    for key in (
        "password",
        "access_key_secret",
        "secret_key",
        "token",
        "api_key",
        "Authorization",
    ):
        assert is_secret_key(key)
    for key in ("shortcut_name", "host", "port", "from_alias"):
        assert not is_secret_key(key)
