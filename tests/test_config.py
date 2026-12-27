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
    assert "channels.mail_providers" in flat
    assert "channels.mail_provider" not in flat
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
    cfg = make_config(channels__mail_providers=["tencent"])
    mgr = ConfigManager(cfg)
    errors = [i for i in mgr.validate() if i.level == "error"]
    tpl = [i for i in errors if i.path == "channels.mail_tencent.template_id"]
    assert tpl and "模板" in tpl[0].message


def test_agently_provider_validation():
    cfg = make_config(channels__mail_providers=["agently"])
    assert [i for i in ConfigManager(cfg).validate() if i.level == "error"] == []
    bad = make_config(
        channels__mail_providers=["agently"],
        channels__mail_agently__timeout_seconds=1,
    )
    errors = [i for i in ConfigManager(bad).validate() if i.level == "error"]
    assert any(i.path == "channels.mail_agently.timeout_seconds" for i in errors)


def test_smtp_validation():
    cfg = make_config(
        channels__mail_providers=["smtp"],
        channels__smtp__host="",
    )
    errors = [i for i in ConfigManager(cfg).validate() if i.level == "error"]
    paths = {i.path for i in errors}
    assert "channels.smtp.host" in paths
    assert "channels.smtp.from_addr" in paths


def test_mail_providers_validation_unknown_and_duplicate():
    cfg = make_config(channels__mail_providers=["aliyun", "gmail", "aliyun"])
    errors = [i for i in ConfigManager(cfg).validate() if i.level == "error"]
    texts = "\n".join(str(i) for i in errors)
    assert "未知邮件服务商" in texts and "gmail" in texts
    assert "不能重复" in texts


def test_mail_providers_multi_with_backup_incomplete_downgrades_to_warning():
    # 首选 agently 配置完整，备用 smtp 未填凭证 → 插件不应被禁用，smtp 仅提示为不可用备用
    cfg = make_config(
        channels__mail_providers=["agently", "smtp"],
        channels__smtp__host="",
    )
    issues = ConfigManager(cfg).validate()
    assert [i for i in issues if i.level == "error"] == []
    warns = [i for i in issues if i.level != "error"]
    assert any(
        i.path == "channels.smtp.host" and "自动跳到下一个" in i.message for i in warns
    )
    # 列表顺序即优先级：mail_providers() 保持顺序
    assert ConfigManager(cfg).mail_providers() == ["agently", "smtp"]
    # 只有一个服务商且不完整 → 仍为错误（禁用态），与旧行为一致
    only_smtp = make_config(channels__mail_providers=["smtp"], channels__smtp__host="")
    assert any(
        i.level == "error" and i.path == "channels.smtp.host"
        for i in ConfigManager(only_smtp).validate()
    )
    # 空列表仅提醒，不禁用
    empty = make_config(channels__mail_providers=[])
    issues = ConfigManager(empty).validate()
    assert [i for i in issues if i.level == "error"] == []
    assert any(i.path == "channels.mail_providers" for i in issues)


def test_mail_providers_legacy_single_value_fallback():
    # 兼容旧配置 channels.mail_provider（无 mail_providers 时）
    cfg = make_config()
    cfg["channels"].pop("mail_providers", None)
    cfg["channels"]["mail_provider"] = "agently"
    mgr = ConfigManager(cfg)
    assert mgr.mail_providers() == ["agently"]
    assert [i for i in mgr.validate() if i.level == "error"] == []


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


def test_sms_channel_removed():
    # 短信链路已移除：sms 配置项不再存在，channels.enabled 也不接受 sms
    mgr = ConfigManager(make_config())
    assert not mgr.is_known_path("channels.sms_provider")
    assert not mgr.is_known_path("channels.sms_common.sign_name")
    assert not mgr.is_known_path("channels.sms_aliyun.access_key_id")
    cfg = make_config(channels__enabled=["sms"])
    errors = [i for i in ConfigManager(cfg).validate() if i.level == "error"]
    assert any(i.path == "channels.enabled" for i in errors)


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
    assert mgr.set("channels.enabled", "email") == ["email"]
    assert mgr.set("channels.enabled", '["email"]') == ["email"]

    with pytest.raises(ValueError):
        mgr.set("security.daily_limit", "abc")
    with pytest.raises(ValueError):
        mgr.set("channels.mail_providers", "gmail")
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
        mgr.preview_change("channels.mail_providers", "unknown")


@pytest.mark.asyncio
async def test_save_uses_callback():
    calls = []

    async def saver():
        calls.append(1)

    mgr = ConfigManager(make_config(), save_cb=saver)
    mgr.set("shortcut.name", "回家")
    await mgr.save()
    assert calls == [1]
