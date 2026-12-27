"""配置校验、读写、脱敏与声明式规则校验测试（P2）。"""

from __future__ import annotations

import json

import pytest
from astrbot_plugin_ios_shortcuts.services.config_manager import (
    ConfigManager,
    flatten_schema,
    load_schema,
)

from tests.conftest import make_config


def test_schema_flatten_contains_key_fields():
    schema = load_schema()
    flat = flatten_schema(schema)
    assert "shortcut.name" in flat
    assert "channels.mail_provider" in flat
    assert "channels.enabled" in flat
    assert "channels.mail_aliyun.access_key_secret" in flat
    assert flat["channels.mail_aliyun.access_key_secret"].get("secret") is True
    assert flat["channels.smtp.password"].get("secret") is True
    assert flat["security.admin_ids"]["type"] == "list"
    assert flat["advanced.declarative_rules"]["type"] == "text"
    # 所有叶子必须有 type
    for path, field in flat.items():
        assert field.get("type"), f"{path} 缺少 type"


def test_valid_default_config_passes(cfg_mgr):
    issues = cfg_mgr.validate()
    assert [i for i in issues if i.level == "error"] == []


def test_missing_required_fields_point_to_exact_path():
    cfg = make_config(
        channels__mail_aliyun__account_name="",
        channels__mail_aliyun__access_key_secret="",
    )
    mgr = ConfigManager(cfg)
    errors = [i for i in mgr.validate() if i.level == "error"]
    paths = {i.path for i in errors}
    assert "channels.mail_aliyun.account_name" in paths
    assert "channels.mail_aliyun.access_key_secret" in paths
    # 错误信息里绝不能出现密钥值
    text = "\n".join(str(i) for i in errors)
    assert "super-secret-value" not in text


def test_tencent_missing_template_hint():
    cfg = make_config(channels__mail_provider="tencent")
    mgr = ConfigManager(cfg)
    errors = [i for i in mgr.validate() if i.level == "error"]
    tpl = [i for i in errors if i.path == "channels.mail_tencent.template_id"]
    assert tpl and "模板" in tpl[0].message


def test_agently_provider_validation():
    cfg = make_config(channels__mail_provider="agently")
    assert [i for i in ConfigManager(cfg).validate() if i.level == "error"] == []
    bad = make_config(
        channels__mail_provider="agently",
        channels__mail_agently__timeout_seconds=1,
    )
    errors = [i for i in ConfigManager(bad).validate() if i.level == "error"]
    assert any(i.path == "channels.mail_agently.timeout_seconds" for i in errors)


def test_smtp_and_sms_validation():
    cfg = make_config(
        channels__mail_provider="smtp",
        channels__smtp__host="",
        channels__sms_provider="aliyun",
        channels__sms_common__sign_name="",
        channels__sms_common__template_id="",
    )
    errors = [i for i in ConfigManager(cfg).validate() if i.level == "error"]
    paths = {i.path for i in errors}
    assert "channels.smtp.host" in paths
    assert "channels.smtp.from_addr" in paths
    assert "channels.sms_common.sign_name" in paths
    assert "channels.sms_common.template_id" in paths
    assert "channels.sms_aliyun.access_key_id" in paths


def test_invalid_options_and_numbers():
    cfg = make_config(
        shortcut__default_app="google",
        shortcut__default_mode="fly",
        security__daily_limit=-1,
        advanced__http_timeout_seconds=0.1,
        advanced__retry_count=99,
        advanced__log_level="TRACE",
    )
    errors = [i for i in ConfigManager(cfg).validate() if i.level == "error"]
    paths = {i.path for i in errors}
    assert {
        "shortcut.default_app",
        "shortcut.default_mode",
        "security.daily_limit",
        "advanced.http_timeout_seconds",
        "advanced.retry_count",
        "advanced.log_level",
    } <= paths


def test_sms_enabled_warns_url_limitation():
    cfg = make_config(
        channels__sms_provider="tencent",
        channels__enabled=["sms"],
        channels__sms_common__sign_name="地图直达",
        channels__sms_common__template_id="123456",
        channels__sms_tencent__sdk_app_id="2400000000",
    )
    warns = [i for i in ConfigManager(cfg).validate() if i.level == "warning"]
    assert any("不允许" in i.message and "链接" in i.message for i in warns)


def test_declarative_rules_validation():
    cfg = make_config()
    mgr = ConfigManager(cfg)
    # 非法 JSON
    mgr.set("advanced.declarative_rules", "not-json")
    errs = mgr.declarative_rule_errors()
    assert errs and "JSON" in errs[0][1]

    # 非法正则
    mgr.set(
        "advanced.declarative_rules", json.dumps([{"name": "bad", "pattern": "(("}])
    )
    assert mgr.declarative_rule_errors()

    # 非法捕获组
    mgr.set(
        "advanced.declarative_rules",
        json.dumps([{"name": "badgroup", "pattern": r"lat=(?P<evil>\d+)"}]),
    )
    errs = mgr.declarative_rule_errors()
    assert errs and "不支持的命名捕获组" in errs[0][1]

    # 合法规则
    spec = {
        "name": "demo_map",
        "pattern": r"https://m\.demo\.com/p\?lat=(?P<to_lat>-?\d+\.\d+)&lng=(?P<to_lng>-?\d+\.\d+)&n=(?P<name>[^&\s]+)",
        "app": "amap",
        "type": "loc",
        "sys": "gcj02",
    }
    mgr.set("advanced.declarative_rules", json.dumps([spec], ensure_ascii=False))
    assert mgr.declarative_rule_errors() == []
    assert len(mgr.declarative_valid_specs()) == 1
    assert [i for i in mgr.validate() if i.level == "error"] == []


def test_masked_show_hides_secrets_and_contacts():
    cfg = make_config(
        channels__smtp__password="smtp-plain-password",
        security__admin_ids=["13800001111"],
        shortcut__name="高德直达",
    )
    mgr = ConfigManager(cfg)
    masked = mgr.masked_json()
    assert "super-secret-value" not in masked
    assert "tencent-secret-value" not in masked
    assert "smtp-plain-password" not in masked
    assert '"***"' in masked
    # 邮箱与手机类文本脱敏
    assert "noreply@example.com" not in masked
    assert "n***@example.com" in masked
    data = json.loads(masked)
    assert data["channels"]["mail_aliyun"]["access_key_secret"] == "***"
    assert data["shortcut"]["name"] == "高德直达"
    # 单项脱敏值
    assert mgr.masked_value("channels.mail_aliyun.access_key_secret") == "***"


def test_set_get_unset_and_coercion():
    mgr = ConfigManager(make_config())
    assert mgr.get("shortcut.name") == "地图直达"
    assert mgr.get("not.exist.path", "fallback") == "fallback"

    assert mgr.set("security.daily_limit", "50") == 50
    assert mgr.set("advanced.http_timeout_seconds", "6.5") == 6.5
    assert mgr.set("security.auto_trigger", "false") is False
    assert mgr.set("channels.enabled", "email,sms") == ["email", "sms"]
    assert mgr.set("channels.enabled", '["email"]') == ["email"]

    with pytest.raises(ValueError):
        mgr.set("security.daily_limit", "abc")
    with pytest.raises(ValueError):
        mgr.set("channels.mail_provider", "gmail")
    with pytest.raises(ValueError):
        mgr.set("channels.enabled", ["email", "fax"])
    with pytest.raises(ValueError):
        mgr.set("no.such.key", "x")

    # unset 恢复默认值
    mgr.set("shortcut.name", "临时名")
    assert mgr.unset("shortcut.name") == "地图直达"
    assert mgr.get("shortcut.name") == "地图直达"


def test_preview_change_masks_and_does_not_mutate():
    mgr = ConfigManager(make_config())
    old, new, converted = mgr.preview_change(
        "channels.mail_aliyun.access_key_secret", "new-secret-123"
    )
    assert old == "***" and new == "***"
    assert converted == "new-secret-123"
    assert mgr.get("channels.mail_aliyun.access_key_secret") == "super-secret-value"
    with pytest.raises(ValueError):
        mgr.preview_change("channels.mail_provider", "unknown")


@pytest.mark.asyncio
async def test_save_uses_callback():
    calls = []

    async def saver():
        calls.append(1)

    mgr = ConfigManager(make_config(), save_cb=saver)
    mgr.set("shortcut.name", "回家")
    await mgr.save()
    assert calls == [1]
